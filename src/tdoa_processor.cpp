#include <tdoa_processor.h>

namespace {
struct BiquadCoefficients {
  float b0;
  float b1;
  float b2;
  float a1;
  float a2;
};

const float FILTER_PI = 3.14159265358979323846f;

BiquadCoefficients makeBiquad(bool highPass, float cutoffHz) {
  const float omega = 2.0f * FILTER_PI * cutoffHz / (float)AUDIO_SAMPLE_RATE;
  const float cosine = cosf(omega);
  const float alpha = sinf(omega) / (2.0f * 0.70710678f);
  const float a0 = 1.0f + alpha;
  BiquadCoefficients coefficients;

  if (highPass) {
    coefficients.b0 = ((1.0f + cosine) * 0.5f) / a0;
    coefficients.b1 = -(1.0f + cosine) / a0;
    coefficients.b2 = coefficients.b0;
  } else {
    coefficients.b0 = ((1.0f - cosine) * 0.5f) / a0;
    coefficients.b1 = (1.0f - cosine) / a0;
    coefficients.b2 = coefficients.b0;
  }

  coefficients.a1 = (-2.0f * cosine) / a0;
  coefficients.a2 = (1.0f - alpha) / a0;
  return coefficients;
}

template<typename State>
float filterSample(float input, const BiquadCoefficients& coefficients, State& state) {
  const float output = coefficients.b0 * input + coefficients.b1 * state.x1 +
    coefficients.b2 * state.x2 - coefficients.a1 * state.y1 - coefficients.a2 * state.y2;
  state.x2 = state.x1;
  state.x1 = input;
  state.y2 = state.y1;
  state.y1 = output;
  return output;
}

template<typename State>
void clearFilterState(State& state) {
  state.x1 = 0.0f;
  state.x2 = 0.0f;
  state.y1 = 0.0f;
  state.y2 = 0.0f;
}

const BiquadCoefficients HIGH_PASS_1200 = makeBiquad(true, 1200.0f);
const BiquadCoefficients LOW_PASS_4500 = makeBiquad(false, 4500.0f);
}

TDoAProcessor::TDoAProcessor()
  : _i2s(I2S_NUM_0), _ready(false),
    _roadWidthCm(DEFAULT_ROAD_WIDTH_CM),
    _thresholdDb(DEFAULT_THRESHOLD_DB),
    _lane1Pct(LANE_1_MAX_PCT),
    _lane2Pct(LANE_2_MAX_PCT),
    _cooldownMs(2500),
    _noiseActive(false),
    _eventEmittedForBurst(false),
    _hasEmittedEvent(false),
    _lastEventTime(0),
    _settingsChanged(false),
    _settingsMux(portMUX_INITIALIZER_UNLOCKED),
    _accumCount(0),
    _accumMaxDb(0.0f),
    _accumDb1(0.0f),
    _accumDb2(0.0f),
    _accumTimeDiffUs(0.0f),
    _accumPosCm(0.0f),
    _accumCorrelation(0.0f),
    _accumWeight(0.0f),
    _noiseFloorDb(55.0f),
    _noiseFloorInit(false),
    _lastAboveTime(0) {
  clearFilterState(_highPass1);
  clearFilterState(_highPass1b);
  clearFilterState(_highPass2);
  clearFilterState(_highPass2b);
  clearFilterState(_lowPass1);
  clearFilterState(_lowPass2);
}

void TDoAProcessor::setSettings(float widthCm, float thresholdDb, float lane1Pct, float lane2Pct, uint32_t cooldownMs) {
  portENTER_CRITICAL(&_settingsMux);
  if (widthCm >= 10.0f && widthCm <= 100.0f) _roadWidthCm = widthCm;
  if (thresholdDb >= 40.0f && thresholdDb <= 120.0f) _thresholdDb = thresholdDb;
  if (lane1Pct >= 0.0f && lane1Pct < lane2Pct && lane2Pct <= 100.0f) {
    _lane1Pct = lane1Pct;
    _lane2Pct = lane2Pct;
  }
  if (cooldownMs >= 2000 && cooldownMs <= 3000) _cooldownMs = cooldownMs;
  _settingsChanged = true;
  portEXIT_CRITICAL(&_settingsMux);
}

bool TDoAProcessor::begin() {
  _i2s.setPins(I2S0_SCK_PIN, I2S0_WS_PIN, -1, I2S0_SD_PIN);
  if (_i2s.begin(I2S_MODE_STD, AUDIO_SAMPLE_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO, I2S_STD_SLOT_BOTH)) {
    _ready = true;
    Serial.println("[TDoAProcessor] Khởi tạo I2S Stereo 48kHz thành công!");
    return true;
  }
  Serial.println("[TDoAProcessor] LỖI: Không thể khởi tạo I2S Stereo!");
  return false;
}

float TDoAProcessor::calculateBestLag(int maxDelaySamples, float& outMaxCorrelation) {
  float correlations[401] = {};
  float maxCorr = -1e20f;
  int bestLagIndex = 0;

  for (int lag = -maxDelaySamples; lag <= maxDelaySamples; lag++) {
    float corr = 0.0f;
    float sumSq1 = 0.0f;
    float sumSq2 = 0.0f;
    int startIdx = (lag < 0) ? -lag : 0;
    int endIdx = (lag > 0) ? (AUDIO_BUFFER_SAMPLES - lag) : AUDIO_BUFFER_SAMPLES;

    for (int i = startIdx; i < endIdx; i++) {
      float v1 = _filteredMic1[i];
      float v2 = _filteredMic2[i + lag];
      corr += v1 * v2;
      sumSq1 += v1 * v1;
      sumSq2 += v2 * v2;
    }

    float norm = sqrt(sumSq1 * sumSq2);
    if (norm > 1.0e-12f) {
      corr /= norm;
    } else {
      corr = 0.0f;
    }

    if (corr > maxCorr) {
      maxCorr = corr;
      bestLagIndex = lag + maxDelaySamples;
    }
    correlations[lag + maxDelaySamples] = corr;
  }

  outMaxCorrelation = constrain(maxCorr, 0.0f, 1.0f);
  float fractionalOffset = 0.0f;
  if (bestLagIndex > 0 && bestLagIndex < (maxDelaySamples * 2)) {
    const float previous = correlations[bestLagIndex - 1];
    const float current = correlations[bestLagIndex];
    const float next = correlations[bestLagIndex + 1];
    const float denominator = previous - 2.0f * current + next;
    if (fabsf(denominator) > 1.0e-6f) {
      fractionalOffset = constrain(0.5f * (previous - next) / denominator, -0.5f, 0.5f);
    }
  }
  return (float)(bestLagIndex - maxDelaySamples) + fractionalOffset;
}

bool TDoAProcessor::process(NoiseEvent& outEvent, float& outLiveDb1, float& outLiveDb2) {
  if (!_ready) return false;

  size_t bytesRead = _i2s.readBytes((char*)_rawBuffer, sizeof(_rawBuffer));
  int samplesRead = bytesRead / (sizeof(int32_t) * 2);

  if (samplesRead != AUDIO_BUFFER_SAMPLES) return false;

  float roadWidthCm;
  float thresholdDb;
  float lane1Pct;
  float lane2Pct;
  uint32_t cooldownMs;
  bool settingsChanged;
  portENTER_CRITICAL(&_settingsMux);
  roadWidthCm = _roadWidthCm;
  thresholdDb = _thresholdDb;
  lane1Pct = _lane1Pct;
  lane2Pct = _lane2Pct;
  cooldownMs = _cooldownMs;
  settingsChanged = _settingsChanged;
  _settingsChanged = false;
  portEXIT_CRITICAL(&_settingsMux);
  if (settingsChanged) {
    resetAccumulation();
    _noiseActive = false;
    _eventEmittedForBurst = false;
  }

  // 1. Tách tín hiệu Stereo & Khử DC Offset
  int64_t sum1 = 0, sum2 = 0;
  for (int i = 0; i < AUDIO_BUFFER_SAMPLES; i++) {
    sum1 += (_rawBuffer[i * 2] >> 8);
    sum2 += (_rawBuffer[i * 2 + 1] >> 8);
  }
  int32_t mean1 = sum1 / AUDIO_BUFFER_SAMPLES;
  int32_t mean2 = sum2 / AUDIO_BUFFER_SAMPLES;

  double sumSq1 = 0.0, sumSq2 = 0.0;
  for (int i = 0; i < AUDIO_BUFFER_SAMPLES; i++) {
    const float v1 = (float)((_rawBuffer[i * 2] >> 8) - mean1);
    const float v2 = (float)((_rawBuffer[i * 2 + 1] >> 8) - mean2);
    // Giữ nguyên tín hiệu gốc cho AudioRecorder ghi WAV 3s nghe tự nhiên
    _mic1Signal[i] = v1;
    _mic2Signal[i] = v2;
    // Lọc High-Pass bậc 4 ở 1200Hz + Low-Pass 4500Hz để cắt tiếng nói trầm trong lớp
    const float hp1 = filterSample(filterSample(v1, HIGH_PASS_1200, _highPass1), HIGH_PASS_1200, _highPass1b);
    const float hp2 = filterSample(filterSample(v2, HIGH_PASS_1200, _highPass2), HIGH_PASS_1200, _highPass2b);
    const float f1 = filterSample(hp1, LOW_PASS_4500, _lowPass1);
    const float f2 = filterSample(hp2, LOW_PASS_4500, _lowPass2);
    _filteredMic1[i] = f1;
    _filteredMic2[i] = f2;
    sumSq1 += (double)f1 * (double)f1;
    sumSq2 += (double)f2 * (double)f2;
  }

  // 2. Tính mức dB trên dải 1200-4500 Hz (chuẩn dBSPL theo datasheet INMP441)
  float rms1 = sqrt((float)(sumSq1 / AUDIO_BUFFER_SAMPLES));
  float rms2 = sqrt((float)(sumSq2 / AUDIO_BUFFER_SAMPLES));
  float dbFS1 = 20.0f * log10(max(rms1, 1.0f) / 8388608.0f);
  float dbFS2 = 20.0f * log10(max(rms2, 1.0f) / 8388608.0f);
  float db1 = constrain(dbFS1 + 120.0f, 0.0f, 130.0f);
  float db2 = constrain(dbFS2 + 120.0f, 0.0f, 130.0f);
  float maxDb = max(db1, db2);

  outLiveDb1 = db1;
  outLiveDb2 = db2;

  const uint32_t now = millis();
  if (!_noiseFloorInit) {
    _noiseFloorDb = maxDb;
    _noiseFloorInit = true;
  } else if (!_noiseActive) {
    // Cập nhật chậm nền ồn môi trường trong lớp học
    _noiseFloorDb = 0.985f * _noiseFloorDb + 0.015f * maxDb;
  }
  const float effectiveThresh = max(thresholdDb, _noiseFloorDb + 8.0f);

  if (maxDb >= effectiveThresh) {
    _lastAboveTime = now;
    if (!_noiseActive) {
      _noiseActive = true;
      _eventEmittedForBurst = false;
      resetAccumulation();
    }
  } else {
    if (!_noiseActive) return false;
    // Cho phép hụt ngắn < 300ms trong 1 đợt còi/ồn trước khi reset
    if (maxDb < (effectiveThresh - 4.0f) && (now - _lastAboveTime > 300)) {
      _noiseActive = false;
      _eventEmittedForBurst = false;
      resetAccumulation();
      return false;
    }
    if (maxDb < effectiveThresh) return false;
  }

  if (_eventEmittedForBurst) return false;

  int maxDelaySamples = (int)ceil((roadWidthCm / SPEED_OF_SOUND_CM_S) * AUDIO_SAMPLE_RATE) + 4;
  if (maxDelaySamples > 200) maxDelaySamples = 200;

  float maxCorr = 0.0f;
  const float bestLag = calculateBestLag(maxDelaySamples, maxCorr);
  if (maxCorr < 0.30f) return false;

  const float timeDiffSec = bestLag / (float)AUDIO_SAMPLE_RATE;
  const float timeDiffUs = timeDiffSec * 1000000.0f;

  // bestLag > 0 => Mic1 nhận trước => nguồn gần Mic1 => posCm nhỏ
  float posCm = (roadWidthCm - (SPEED_OF_SOUND_CM_S * timeDiffSec)) / 2.0f;

  const float dbDiff = db1 - db2;
  const float ampWeight = constrain(dbDiff * 0.4f, -roadWidthCm * 0.25f, roadWidthCm * 0.25f);
  posCm = constrain(posCm - ampWeight, 0.0f, roadWidthCm);

  const int triggerSamples = 15;
  if (_accumCount < triggerSamples) {
    _accumMaxDb += maxDb * maxCorr;
    _accumDb1 += db1 * maxCorr;
    _accumDb2 += db2 * maxCorr;
    _accumTimeDiffUs += timeDiffUs * maxCorr;
    _accumPosCm += posCm * maxCorr;
    _accumCorrelation += maxCorr * maxCorr;
    _accumWeight += maxCorr;
    _accumCount++;
  }

  if (_accumCount >= triggerSamples &&
      (!_hasEmittedEvent || (now - _lastEventTime >= cooldownMs))) {
    const float avgMaxDb = _accumMaxDb / _accumWeight;
    const float avgDb1 = _accumDb1 / _accumWeight;
    const float avgDb2 = _accumDb2 / _accumWeight;
    const float avgTimeDiffUs = _accumTimeDiffUs / _accumWeight;
    const float avgPosCm = _accumPosCm / _accumWeight;
    const float avgCorrelation = _accumCorrelation / _accumWeight;
    const float avgPosPercent = (avgPosCm / roadWidthCm) * 100.0f;

    uint8_t lane = LANE_CENTER;
    if (avgPosPercent < lane1Pct) {
      lane = LANE_LEFT;
    } else if (avgPosPercent > lane2Pct) {
      lane = LANE_RIGHT;
    }

    outEvent.triggered = true;
    outEvent.maxDb = avgMaxDb;
    outEvent.db1 = avgDb1;
    outEvent.db2 = avgDb2;
    outEvent.timeDiffUs = avgTimeDiffUs;
    outEvent.positionCm = avgPosCm;
    outEvent.positionPercent = avgPosPercent;
    outEvent.correlation = constrain(avgCorrelation, 0.0f, 1.0f);
    outEvent.lane = lane;
    outEvent.timestamp = now;
    _lastEventTime = now;
    _hasEmittedEvent = true;
    _eventEmittedForBurst = true;

    const char* laneNames[] = {"KHÔNG RÕ", "LÀN 1 (TRÁI)", "LÀN 2 (GIỮA)", "LÀN 3 (PHẢI)"};
    Serial.printf("[TDoA] (TB %d lần) Tiếng ồn: %.1f dB | Δt: %.1f us | Corr: %.2f | Vị trí: %.1f cm / %.1f cm (%.1f%%) => %s\n",
      triggerSamples, avgMaxDb, avgTimeDiffUs, outEvent.correlation, avgPosCm, roadWidthCm, avgPosPercent, laneNames[lane]);

    resetAccumulation();
    return true;
  }

  return false;
}

void TDoAProcessor::resetAccumulation() {
  _accumCount = 0;
  _accumMaxDb = 0.0f;
  _accumDb1 = 0.0f;
  _accumDb2 = 0.0f;
  _accumTimeDiffUs = 0.0f;
  _accumPosCm = 0.0f;
  _accumCorrelation = 0.0f;
  _accumWeight = 0.0f;
}


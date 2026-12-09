#pragma once
#include <Arduino.h>
#include <ESP_I2S.h>
#include "config.h"

class TDoAProcessor {
public:
  TDoAProcessor();
  bool begin();
  
  // Xử lý một chu kỳ âm thanh và phát hiện tiếng ồn
  bool process(NoiseEvent& outEvent, float& outLiveDb1, float& outLiveDb2);

  void setSettings(float widthCm, float thresholdDb, float lane1Pct, float lane2Pct, uint32_t cooldownMs);

  float getRoadWidth() const { return _roadWidthCm; }
  float getThreshold() const { return _thresholdDb; }

  const float* getMic1Signal() const { return _mic1Signal; }
  const float* getMic2Signal() const { return _mic2Signal; }

private:
  I2SClass _i2s;
  bool _ready;
  float _roadWidthCm;
  float _thresholdDb;
  float _lane1Pct;
  float _lane2Pct;
  uint32_t _cooldownMs;
  bool _noiseActive;
  bool _eventEmittedForBurst;
  bool _hasEmittedEvent;
  uint32_t _lastEventTime;
  volatile bool _settingsChanged;
  portMUX_TYPE _settingsMux;

  // Bộ tích lũy để lấy trung bình
  int _accumCount;
  float _accumMaxDb;
  float _accumDb1;
  float _accumDb2;
  float _accumTimeDiffUs;
  float _accumPosCm;
  float _accumCorrelation;
  float _accumWeight;

  int32_t _rawBuffer[AUDIO_BUFFER_SAMPLES * 2];
  float _mic1Signal[AUDIO_BUFFER_SAMPLES];
  float _mic2Signal[AUDIO_BUFFER_SAMPLES];
  float _filteredMic1[AUDIO_BUFFER_SAMPLES];
  float _filteredMic2[AUDIO_BUFFER_SAMPLES];

  struct BiquadState {
    float x1;
    float x2;
    float y1;
    float y2;
  };
  BiquadState _highPass1;
  BiquadState _highPass1b;
  BiquadState _highPass2;
  BiquadState _highPass2b;
  BiquadState _lowPass1;
  BiquadState _lowPass2;

  float _noiseFloorDb;
  bool _noiseFloorInit;
  uint32_t _lastAboveTime;

  // Thuật toán Tương Quan Chéo (Cross-Correlation)
  float calculateBestLag(int maxDelaySamples, float& outMaxCorrelation);
  void resetAccumulation();
};


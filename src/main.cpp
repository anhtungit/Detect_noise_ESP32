#include <Arduino.h>
#include <config.h>
#include <tdoa_processor.h>
#include <web_manager.h>
#include <camera_manager.h>
#include <audio_recorder.h>

/*
 * ====================================================================
 *   ESP32-S3: HỆ THỐNG ĐỊNH VỊ TIẾNG ỒN TRÊN ĐƯỜNG (2x INMP441)
 *   MÃ NGUỒN MODULAR - ĐÃ TÁCH THÀNH CÁC THƯ VIỆN RIÊNG BIỆT:
 *     - config.h: Cấu hình chân, Wi-Fi và các thông số
 *     - camera_manager.h/.cpp: Quản lý chụp ảnh OV3660/OV5640
 *     - audio_recorder.h/.cpp: Ghi âm bằng chứng 3s (Ring Buffer PSRAM)
 *     - web_page.h: Giao diện Web HTML5 Canvas 2D
 *     - tdoa_processor.h/.cpp: Xử lý I2S Stereo 48kHz & TDoA
 *     - web_manager.h/.cpp: Quản lý Wi-Fi, WebServer & WebSocket
 * ====================================================================
 */

TDoAProcessor tdoaProcessor;
AudioRecorder audioRecorder;

portMUX_TYPE syncMux = portMUX_INITIALIZER_UNLOCKED;
NoiseEvent syncEvent;
float syncDb1 = 0.0f;
float syncDb2 = 0.0f;

// Callback cập nhật cài đặt từ giao diện Web
void onSettingsChanged(const DeviceSettings& settings) {
  tdoaProcessor.setSettings(settings.roadWidthCm, settings.thresholdDb,
    settings.lane1Pct, settings.lane2Pct, settings.cooldownMs);
  Serial.printf("[Main] Cài đặt: Rộng = %.1f cm, Ngưỡng = %.1f dB, Làn = %.1f/%.1f%%, Cooldown = %lu ms\n",
    settings.roadWidthCm, settings.thresholdDb, settings.lane1Pct, settings.lane2Pct,
    (unsigned long)settings.cooldownMs);
}

// ===== TASK THU ÂM & TÍNH TOÁN TDoA TRÊN CORE 1 =====
void audioTask(void* param) {
  if (!tdoaProcessor.begin()) {
    while (true) delay(1000);
  }

  NoiseEvent ev;
  float db1, db2;

  while (true) {
    if (tdoaProcessor.process(ev, db1, db2)) {
      portENTER_CRITICAL(&syncMux);
      syncEvent = ev;
      syncDb1 = db1;
      syncDb2 = db2;
      portEXIT_CRITICAL(&syncMux);
    } else {
      portENTER_CRITICAL(&syncMux);
      syncDb1 = db1;
      syncDb2 = db2;
      portEXIT_CRITICAL(&syncMux);
    }
    // Đẩy mẫu âm thanh liên tục vào bộ đệm vòng ghi âm
    audioRecorder.feedSamples(tdoaProcessor.getMic1Signal(), tdoaProcessor.getMic2Signal(), AUDIO_BUFFER_SAMPLES);
    // readBytes() đã block chờ DMA đầy (~10.6ms), không cần delay thêm
  }
}

WebManager webManager;
CameraManager cameraManager;

// ===== TASK XỬ LÝ HTTP SERVER TRÊN CORE 0 (KHÔNG CHẶN WEBSOCKET/TDoA) =====
void httpTask(void* param) {
  while (true) {
    webManager.handleHttp();
    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

void setup() {
  Serial.begin(115200);
#if ARDUINO_USB_CDC_ON_BOOT
  Serial.setTxTimeoutMs(0);
#endif
  delay(500);

  Serial.println("\n=======================================================");
  Serial.println("  ESP32-S3: ROAD SOUND LOCALIZATION SYSTEM (2x INMP441)");
  Serial.println("=======================================================");

  // 1. Khởi động Web Server & WebSocket trên Core 0
  webManager.setSettingsCallback(onSettingsChanged);
  webManager.setAudioRecorder(&audioRecorder);
  webManager.setCameraManager(&cameraManager);
  webManager.begin();

  // 2. Khởi tạo Camera OV3660/OV5640
  cameraManager.begin();

  // 3. Khởi tạo Bộ đệm ghi âm 3 giây trong PSRAM
  audioRecorder.begin();

  // 4. Khởi chạy HTTP Server Task trên Core 0 (tránh nghẽn WebSocket trên Core 1)
  xTaskCreatePinnedToCore(
    httpTask,
    "HTTP_ServerTask",
    8192,
    NULL,
    1,
    NULL,
    0 // Ghim Core 0
  );

  // 5. Khởi chạy Audio TDoA Task trên Core 1
  xTaskCreatePinnedToCore(
    audioTask,
    "TDoA_AudioTask",
    8192,
    NULL,
    2,
    NULL,
    1 // Ghim Core 1
  );

  Serial.println("=======================================================\n");
}

unsigned long lastLiveSend = 0;

void loop() {
  // Web Server phản hồi trên Core 0
  webManager.handle();

  unsigned long now = millis();

  // 1. Bắn gói tin sự kiện tức thời khi có tiếng ồn vượt ngưỡng
  bool hasEvent = false;
  NoiseEvent evCopy;
  float liveM1, liveM2;

  portENTER_CRITICAL(&syncMux);
  if (syncEvent.triggered) {
    evCopy = syncEvent;
    syncEvent.triggered = false;
    hasEvent = true;
  }
  liveM1 = syncDb1;
  liveM2 = syncDb2;
  portEXIT_CRITICAL(&syncMux);

  if (hasEvent) {
    // Chỉ bắt đầu bằng chứng một lần khi bộ ghi âm sẵn sàng nhận sự kiện mới.
    audioRecorder.trigger();
    cameraManager.capture();
    webManager.broadcastEvent(evCopy);
  }

  // Khi bộ ghi âm hoàn tất đóng gói file WAV 3 giây -> báo cho Web client
  if (audioRecorder.isReady()) {
    audioRecorder.clearReady();
    webManager.broadcastAudioReady();
  }

  // 2. Gửi định kỳ mức dB trực tiếp (10 lần/giây)
  if (now - lastLiveSend >= 100) {
    lastLiveSend = now;
    webManager.broadcastLiveDb(liveM1, liveM2);
  }
}

#include <web_manager.h>
#include <web_page.h>
#include <telegram_config.h>
#include <camera_manager.h>
#include <audio_recorder.h>
#include <ArduinoJson.h>
#include <esp_wifi.h>

WebManager* WebManager::_instance = nullptr;

WebManager::WebManager()
  : _server(80), _webSocket(81), _settingsCallback(nullptr), _camManager(nullptr), _audioRecorder(nullptr),
    _settings{DEFAULT_ROAD_WIDTH_CM, DEFAULT_THRESHOLD_DB, LANE_1_MAX_PCT, LANE_2_MAX_PCT, 2500},
    _nextEventId(0), _lastEventId(0), _lastReconnectAttempt(0), _preferencesReady(false), _ntpConfigured(false),
    _settingsMux(portMUX_INITIALIZER_UNLOCKED) {
  _instance = this;
}

void WebManager::onWebSocketEvent(uint8_t num, WStype_t type, uint8_t * payload, size_t length) {
  if (_instance) {
    _instance->handleWebSocket(num, type, payload, length);
  }
}

void WebManager::handleWebSocket(uint8_t num, WStype_t type, uint8_t * payload, size_t length) {
  if (type == WStype_CONNECTED) {
    sendConfig(num);
    return;
  }

  if (type == WStype_TEXT) {
    JsonDocument message;
    DeserializationError parseError = deserializeJson(message, payload, length);
    if (parseError) {
      _webSocket.sendTXT(num, "{\"error\":\"invalid_json\"}");
      return;
    }

    const char* command = message["cmd"] | "";
    if (message["time"].is<uint32_t>()) {
      const uint32_t seconds = message["time"].as<uint32_t>();
      if (seconds > 1700000000UL) {
        struct timeval tv = { .tv_sec = (time_t)seconds, .tv_usec = 0 };
        settimeofday(&tv, NULL);
        Serial.printf("[WebManager] Đã đồng bộ giờ thực RTC: %lu\n", (unsigned long)seconds);
      }
    }

    if (strcmp(command, "capture") == 0) {
      if (_camManager) {
        if (!_camManager->isInitialized()) {
          _camManager->begin();
        }
        bool ok = _camManager->capture();
        if (ok) {
          Serial.println("[WebManager] Chụp ảnh thử thành công, phát thông báo cập nhật ảnh!");
          _webSocket.broadcastTXT("{\"cam_ok\":1}");
        } else {
          char errBuf[128];
          snprintf(errBuf, sizeof(errBuf), "{\"cam_err\":1,\"code\":\"0x%x\"}", (unsigned int)_camManager->getInitError());
          _webSocket.broadcastTXT(errBuf);
          Serial.printf("[WebManager] Chụp ảnh thử thất bại, mã lỗi: 0x%x\n", (unsigned int)_camManager->getInitError());
        }
      }
    }

    if (strcmp(command, "set") == 0) {
      DeviceSettings updated = _settings;
      bool hasSetting = false;
      const auto readFloat = [&message, &hasSetting](const char* key, float& value) {
        if (message[key].isNull()) return true;
        if (!message[key].is<float>()) return false;
        value = message[key].as<float>();
        hasSetting = true;
        return true;
      };
      if (!readFloat("width", updated.roadWidthCm) ||
          !readFloat("roadWidth", updated.roadWidthCm) ||
          !readFloat("thresh", updated.thresholdDb) ||
          !readFloat("thresholdDb", updated.thresholdDb) ||
          !readFloat("lane1Pct", updated.lane1Pct) ||
          !readFloat("lane2Pct", updated.lane2Pct)) {
        _webSocket.sendTXT(num, "{\"error\":\"invalid_config\"}");
        return;
      }
      if (!message["cooldownMs"].isNull()) {
        if (!message["cooldownMs"].is<uint32_t>()) {
          _webSocket.sendTXT(num, "{\"error\":\"invalid_config\"}");
          return;
        }
        updated.cooldownMs = message["cooldownMs"].as<uint32_t>();
        hasSetting = true;
      }

      if (!hasSetting || !isValidSettings(updated)) {
        _webSocket.sendTXT(num, "{\"error\":\"invalid_config\"}");
        return;
      }
      if (!saveSettings(updated)) {
        _webSocket.sendTXT(num, "{\"error\":\"config_save_failed\"}");
        return;
      }
      applySettings(updated);
      broadcastConfig();
    }
  }
}

void WebManager::handleRoot() {
  _server.send(200, "text/html; charset=utf-8", INDEX_HTML);
}

void WebManager::sendBufferChunked(const uint8_t* data, size_t totalSize, const char* contentType) {
  _server.setContentLength(totalSize);
  _server.send(200, contentType, "");
  WiFiClient client = _server.client();
  client.setNoDelay(true);
  const size_t chunkSize = 4096;
  size_t sent = 0;
  int stallCount = 0;

  while (sent < totalSize && client.connected()) {
    const size_t toSend = min(chunkSize, totalSize - sent);
    const size_t written = client.write(data + sent, toSend);
    if (written == 0) {
      if (++stallCount > 2000) break;
      vTaskDelay(pdMS_TO_TICKS(1));
      continue;
    }
    stallCount = 0;
    sent += written;
    taskYIELD();
  }
}

void WebManager::handlePhoto() {
  if (_camManager && _camManager->hasPhoto()) {
    if (_camManager->lockPhoto(100)) {
      _server.sendHeader("Cache-Control", "no-cache, no-store, must-revalidate");
      _server.sendHeader("Pragma", "no-cache");
      _server.sendHeader("Expires", "-1");
      if (_server.hasArg("dl")) {
        _server.sendHeader("Content-Disposition", "attachment; filename=\"evidence.jpg\"");
      }
      sendBufferChunked(_camManager->getLatestPhotoData(), _camManager->getLatestPhotoSize(), "image/jpeg");
      _camManager->unlockPhoto();
      return;
    }
  }
  _server.send(404, "text/plain", "Chua co anh");
}

void WebManager::handleAudio() {
  if (_audioRecorder && _audioRecorder->getWavData()) {
    if (_audioRecorder->lockWav(100)) {
      _server.sendHeader("Cache-Control", "no-cache, no-store, must-revalidate");
      _server.sendHeader("Pragma", "no-cache");
      _server.sendHeader("Expires", "-1");
      _server.sendHeader("Content-Disposition", "inline; filename=\"evidence_3s.wav\"");
      sendBufferChunked(_audioRecorder->getWavData(), _audioRecorder->getWavSize(), "audio/wav");
      _audioRecorder->unlockWav();
      return;
    }
  }
  _server.send(404, "text/plain", "Chua co file ghi am");
}

void WebManager::handleConfig() {
  DeviceSettings cfg;
  portENTER_CRITICAL(&_settingsMux);
  cfg = _settings;
  portEXIT_CRITICAL(&_settingsMux);

  JsonDocument document;
  JsonObject config = document["config"].to<JsonObject>();
  config["roadWidth"] = cfg.roadWidthCm;
  config["thresholdDb"] = cfg.thresholdDb;
  config["lane1Pct"] = cfg.lane1Pct;
  config["lane2Pct"] = cfg.lane2Pct;
  config["cooldownMs"] = cfg.cooldownMs;
  String json;
  serializeJson(document, json);
  _server.sendHeader("Cache-Control", "no-cache, no-store, must-revalidate");
  _server.send(200, "application/json; charset=utf-8", json);
}

void WebManager::sendConfig(uint8_t clientNum) {
  JsonDocument document;
  JsonObject config = document["config"].to<JsonObject>();
  config["roadWidth"] = _settings.roadWidthCm;
  config["thresholdDb"] = _settings.thresholdDb;
  config["lane1Pct"] = _settings.lane1Pct;
  config["lane2Pct"] = _settings.lane2Pct;
  config["cooldownMs"] = _settings.cooldownMs;
  String json;
  serializeJson(document, json);
  _webSocket.sendTXT(clientNum, json);
}

void WebManager::broadcastConfig() {
  JsonDocument document;
  JsonObject config = document["config"].to<JsonObject>();
  config["roadWidth"] = _settings.roadWidthCm;
  config["thresholdDb"] = _settings.thresholdDb;
  config["lane1Pct"] = _settings.lane1Pct;
  config["lane2Pct"] = _settings.lane2Pct;
  config["cooldownMs"] = _settings.cooldownMs;
  String json;
  serializeJson(document, json);
  _webSocket.broadcastTXT(json);
}

bool WebManager::isValidSettings(const DeviceSettings& settings) const {
  return settings.roadWidthCm >= 10.0f && settings.roadWidthCm <= 100.0f &&
    settings.thresholdDb >= 40.0f && settings.thresholdDb <= 120.0f &&
    settings.lane1Pct >= 0.0f && settings.lane1Pct < settings.lane2Pct &&
    settings.lane2Pct <= 100.0f && settings.cooldownMs >= 2000 &&
    settings.cooldownMs <= 3000;
}

bool WebManager::saveSettings(const DeviceSettings& settings) {
  if (!_preferencesReady) {
    Serial.println("[WebManager] LỖI: NVS chưa sẵn sàng, không thể lưu cấu hình.");
    return false;
  }

  JsonDocument document;
  document["roadWidth"] = settings.roadWidthCm;
  document["thresholdDb"] = settings.thresholdDb;
  document["lane1Pct"] = settings.lane1Pct;
  document["lane2Pct"] = settings.lane2Pct;
  document["cooldownMs"] = settings.cooldownMs;
  String json;
  serializeJson(document, json);
  if (_preferences.putString("settings", json) == 0) {
    Serial.println("[WebManager] LỖI: Không ghi được cấu hình vào NVS.");
    return false;
  }
  return true;
}

void WebManager::applySettings(const DeviceSettings& settings) {
  portENTER_CRITICAL(&_settingsMux);
  _settings = settings;
  portEXIT_CRITICAL(&_settingsMux);
  if (_settingsCallback) _settingsCallback(settings);
}

void WebManager::startNtpSync() {
  if (WiFi.status() != WL_CONNECTED || _ntpConfigured) return;
  configTime(0, 0, "pool.ntp.org", "time.nist.gov");
  _ntpConfigured = true;
  Serial.println("[WebManager] Đã yêu cầu đồng bộ thời gian qua NTP.");
}

void WebManager::handleTelegramConfig() {
  char jsonBuf[384];
  snprintf(jsonBuf, sizeof(jsonBuf),
    "{\"bot_token\":\"%s\",\"chat_id\":\"%s\",\"auto_send\":%s}",
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_AUTO_SEND ? "true" : "false");
  _server.sendHeader("Cache-Control", "no-cache, no-store, must-revalidate");
  _server.send(200, "application/json; charset=utf-8", jsonBuf);
}

void WebManager::begin() {
  _preferencesReady = _preferences.begin("noise-config", false);
  if (!_preferencesReady) {
    Serial.println("[WebManager] LỖI: Không mở được NVS, dùng cấu hình mặc định.");
  } else {
    String stored = _preferences.getString("settings", "");
    if (stored.length() > 0) {
      JsonDocument document;
      DeserializationError parseError = deserializeJson(document, stored);
      DeviceSettings saved = _settings;
      if (!parseError) {
        saved.roadWidthCm = document["roadWidth"] | saved.roadWidthCm;
        saved.thresholdDb = document["thresholdDb"] | saved.thresholdDb;
        saved.lane1Pct = document["lane1Pct"] | saved.lane1Pct;
        saved.lane2Pct = document["lane2Pct"] | saved.lane2Pct;
        saved.cooldownMs = document["cooldownMs"] | saved.cooldownMs;
        if (isValidSettings(saved)) {
          _settings = saved;
        } else {
          Serial.println("[WebManager] LỖI: Cấu hình NVS không hợp lệ, dùng mặc định.");
        }
      } else {
        Serial.println("[WebManager] LỖI: Không đọc được cấu hình NVS, dùng mặc định.");
      }
    }
  }
  applySettings(_settings);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_STA_SSID, WIFI_STA_PASS);

  Serial.println("\n-------------------------------------------------------");
  Serial.printf("[WebManager] Dang ket noi Wi-Fi: %s ...\n", WIFI_STA_SSID);

  int retries = 0;
  while (WiFi.status() != WL_CONNECTED && retries < 25) {
    delay(400);
    Serial.print(".");
    retries++;
  }

  if (WiFi.status() == WL_CONNECTED) {
    WiFi.setSleep(false);
    esp_wifi_set_ps(WIFI_PS_NONE);
    Serial.println("\n[WebManager] Da ket noi Wi-Fi thanh cong!");
    Serial.print("[WebManager] Dia chi IP STA:   http://");
    Serial.println(WiFi.localIP());
    startNtpSync();
  } else {
    Serial.println("\n[WebManager] Khong the ket noi Wi-Fi! Bat che do AP du phong...");
    WiFi.disconnect(true);
    delay(100);
    WiFi.mode(WIFI_AP);
    WiFi.softAP(AP_SSID_NAME, AP_PASSWORD);
    delay(100);
    Serial.print("[WebManager] Dia chi Web AP:   http://");
    Serial.println(WiFi.softAPIP());
  }

  if (MDNS.begin(MDNS_HOST_NAME)) {
    Serial.printf("[WebManager] Ten mDNS:         http://%s.local\n", MDNS_HOST_NAME);
  }
  Serial.println("-------------------------------------------------------");

  _server.on("/", [this]() { this->handleRoot(); });
  _server.on("/photo.jpg", [this]() { this->handlePhoto(); });
  _server.on("/audio.wav", [this]() { this->handleAudio(); });
  _server.on("/config", [this]() { this->handleConfig(); });
  _server.on("/telegram_config.json", [this]() { this->handleTelegramConfig(); });
  _server.begin();

  _webSocket.begin();
  _webSocket.onEvent(onWebSocketEvent);
  Serial.println("[WebManager] Web Server & WebSocket đã sẵn sàng!");
}

void WebManager::handleHttp() {
  _server.handleClient();
}

void WebManager::handle() {
  _webSocket.loop();
  if (WiFi.getMode() == WIFI_STA) {
    if (WiFi.status() == WL_CONNECTED) {
      startNtpSync();
    } else {
      _ntpConfigured = false;
      const uint32_t now = millis();
      if (now - _lastReconnectAttempt >= 10000) {
        _lastReconnectAttempt = now;
        WiFi.reconnect();
      }
    }
  }
}

uint8_t WebManager::connectedClients() const {
  return const_cast<WebSocketsServer&>(_webSocket).connectedClients();
}

void WebManager::broadcastEvent(const NoiseEvent& ev) {
  _lastEventId = ++_nextEventId;

  char jsonBuf[384];
  snprintf(jsonBuf, sizeof(jsonBuf),
    "{\"event\":{\"id\":%lu,\"db\":%.1f,\"m1\":%.1f,\"m2\":%.1f,\"tdoa\":%.1f,\"pos\":%.1f,\"pct\":%.1f,\"lane\":%u,\"corr\":%.3f,\"photo\":1}}",
    (unsigned long)_lastEventId, ev.maxDb, ev.db1, ev.db2, ev.timeDiffUs, ev.positionCm,
    ev.positionPercent, (unsigned int)ev.lane, constrain(ev.correlation, 0.0f, 1.0f));
  _webSocket.broadcastTXT(jsonBuf);
}

void WebManager::broadcastAudioReady() {
  char jsonBuf[64];
  snprintf(jsonBuf, sizeof(jsonBuf), "{\"audio_ready\":1,\"id\":%lu}", (unsigned long)_lastEventId);
  _webSocket.broadcastTXT(jsonBuf);
}

void WebManager::broadcastLiveDb(float db1, float db2) {
  if (connectedClients() == 0) return;

  char liveBuf[128];
  snprintf(liveBuf, sizeof(liveBuf), "{\"live\":{\"m1\":%.1f,\"m2\":%.1f}}", db1, db2);
  _webSocket.broadcastTXT(liveBuf);
}


#pragma once
#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <WebSocketsServer.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include "config.h"

class CameraManager;
class AudioRecorder;

struct DeviceSettings {
  float roadWidthCm;
  float thresholdDb;
  float lane1Pct;
  float lane2Pct;
  uint32_t cooldownMs;
};

typedef void (*SettingsCallback)(const DeviceSettings& settings);

class WebManager {
public:
  WebManager();
  void begin();
  void handle();
  void handleHttp();

  void setSettingsCallback(SettingsCallback cb) { _settingsCallback = cb; }
  void setCameraManager(CameraManager* cam) { _camManager = cam; }
  void setAudioRecorder(AudioRecorder* rec) { _audioRecorder = rec; }

  void broadcastEvent(const NoiseEvent& ev);
  void broadcastLiveDb(float db1, float db2);
  void broadcastAudioReady();
  uint8_t connectedClients() const;

private:
  WebServer _server;
  WebSocketsServer _webSocket;
  SettingsCallback _settingsCallback;
  CameraManager* _camManager;
  AudioRecorder* _audioRecorder;
  Preferences _preferences;
  DeviceSettings _settings;
  uint32_t _nextEventId;
  uint32_t _lastEventId;
  uint32_t _lastReconnectAttempt;
  bool _preferencesReady;
  bool _ntpConfigured;
  mutable portMUX_TYPE _settingsMux;

  static WebManager* _instance;
  static void onWebSocketEvent(uint8_t num, WStype_t type, uint8_t * payload, size_t length);
  void handleWebSocket(uint8_t num, WStype_t type, uint8_t * payload, size_t length);
  void handleRoot();
  void handlePhoto();
  void handleAudio();
  void sendBufferChunked(const uint8_t* data, size_t totalSize, const char* contentType);
  void handleTelegramConfig();
  void handleConfig();
  void sendConfig(uint8_t clientNum);
  void broadcastConfig();
  bool isValidSettings(const DeviceSettings& settings) const;
  bool saveSettings(const DeviceSettings& settings);
  void applySettings(const DeviceSettings& settings);
  void startNtpSync();
};


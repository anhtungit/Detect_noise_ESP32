"""
mock_esp32.py: Giả lập ESP32-S3 (HTTP :8080 + WebSocket :8081) theo đúng API Contract
để Nhóm 2 phát triển & kiểm thử độc lập không cần phần cứng thật.
"""

import argparse
import asyncio
import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import threading
import time
import wave
import numpy as np
import websockets


def build_sample_wav_bytes(duration_sec=3, sample_rate=48000):
    """Tạo file WAV PCM mono 16-bit 48kHz có tiếng còi xe mô phỏng ở giữa đoạn 3s."""
    n_samples = duration_sec * sample_rate
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)

    # Tiếng nền nhẹ suốt 3 giây
    signal = 0.02 * np.sin(2.0 * np.pi * 120.0 * t)

    # Tiếng còi xe 2 tông (440 Hz + 554 Hz) từ 1.1s đến 2.1s với fade-in/fade-out mượt
    horn_mask = (t >= 1.1) & (t <= 2.1)
    env = np.zeros_like(t)
    horn_t = t[horn_mask] - 1.1
    fade = np.minimum(1.0, np.minimum(horn_t / 0.05, (1.0 - horn_t) / 0.05))
    env[horn_mask] = fade
    horn = 0.35 * (0.55 * np.sin(2.0 * np.pi * 440.0 * t) + 0.45 * np.sin(2.0 * np.pi * 554.0 * t))
    signal += env * horn

    pcm = np.clip(signal * 32767.0, -32768, 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


class MockESP32State:
    def __init__(self):
        self.config = {
            "width": 30.0,
            "thresh": 75.0,
            "lane1_pct": 38.5,
            "lane2_pct": 74.0,
            "cooldown_ms": 3000,
        }
        self.wav_bytes = build_sample_wav_bytes()
        self.current_photo_bytes = self._load_first_image("dataset/images/empty_*.jpg")
        self.event_counter = 0
        self.clients = set()
        self.loop = None

    def _load_first_image(self, pattern):
        files = sorted(glob.glob(pattern))
        if not files:
            files = sorted(glob.glob("dataset/images/*.jpg"))
        if not files:
            return b""
        with open(files[0], "rb") as f:
            return f.read()

    def set_photo(self, img_path):
        with open(img_path, "rb") as f:
            self.current_photo_bytes = f.read()


def make_http_handler(state: MockESP32State):
    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/config":
                body = json.dumps({"config": state.config}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/photo.jpg":
                data = state.current_photo_bytes
                if not data:
                    self.send_error(404, "Chua co anh")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/audio.wav":
                data = state.wav_bytes
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404, "Not Found")

    return MockHandler


class MockESP32Server:
    def __init__(self, host="127.0.0.1", http_port=8080, ws_port=8081):
        self.host = host
        self.http_port = http_port
        self.ws_port = ws_port
        self.state = MockESP32State()
        self.http_server = None
        self.http_thread = None
        self.ws_server = None

    async def _ws_handler(self, websocket):
        self.state.clients.add(websocket)
        try:
            await websocket.send(json.dumps({"config": self.state.config}))
            async for _ in websocket:
                pass
        except websockets.ConnectionClosed:
            pass
        finally:
            self.state.clients.discard(websocket)

    async def start(self):
        self.state.loop = asyncio.get_running_loop()
        handler_cls = make_http_handler(self.state)
        self.http_server = ThreadingHTTPServer((self.host, self.http_port), handler_cls)
        self.http_thread = threading.Thread(target=self.http_server.serve_forever, daemon=True)
        self.http_thread.start()
        self.ws_server = await websockets.serve(self._ws_handler, self.host, self.ws_port)
        print(f"[MockESP32] HTTP tại http://{self.host}:{self.http_port} | WS tại ws://{self.host}:{self.ws_port}/")

    async def stop(self):
        if self.ws_server:
            self.ws_server.close()
            await self.ws_server.wait_closed()
        if self.http_server:
            self.http_server.shutdown()
            self.http_server.server_close()

    async def broadcast_json(self, payload: dict):
        msg = json.dumps(payload)
        dead = []
        for ws in list(self.state.clients):
            try:
                await ws.send(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.state.clients.discard(ws)

    async def trigger_scenario_event(self, img_path: str, lane: int, db: float = 90.5, corr: float = 0.82, wav_delay: float = 0.4):
        self.state.set_photo(img_path)
        self.state.event_counter += 1
        ev_id = self.state.event_counter
        pos_pct = 20.0 if lane == 1 else (55.0 if lane == 2 else 85.0)
        pos_cm = round(self.state.config["width"] * pos_pct / 100.0, 1)

        await self.broadcast_json(
            {
                "event": {
                    "id": ev_id,
                    "db": db,
                    "m1": db - 1.5,
                    "m2": db,
                    "tdoa": -120.0 if lane == 1 else (0.0 if lane == 2 else 120.0),
                    "pos": pos_cm,
                    "pct": pos_pct,
                    "lane": lane,
                    "corr": corr,
                    "photo": 1,
                }
            }
        )
        await asyncio.sleep(wav_delay)
        await self.broadcast_json({"audio_ready": 1, "id": ev_id})
        return ev_id

    async def force_disconnect_clients(self):
        for ws in list(self.state.clients):
            await ws.close()
        self.state.clients.clear()


def pick_sample(pattern):
    files = sorted(glob.glob(pattern))
    if not files:
        raise FileNotFoundError(f"Không tìm thấy ảnh mẫu: {pattern}")
    return files[0]


async def run_scenarios(server: MockESP32Server):
    while not server.state.clients:
        await asyncio.sleep(0.2)
    await asyncio.sleep(0.5)

    scenarios = [
        (pick_sample("dataset/images/empty_*.jpg"), 2, 85.0, 0.45, "Đường trống có tiếng ồn"),
        (pick_sample("dataset/images/lane1_*.jpg"), 1, 91.2, 0.86, "Xe ở Làn 1"),
        (pick_sample("dataset/images/lane3_*.jpg"), 3, 89.8, 0.81, "Xe ở Làn 3"),
        (pick_sample("dataset/images/multi_*.jpg"), 2, 95.4, 0.88, "Nhiều xe (phạt Làn 2)"),
    ]
    for img_path, lane, db, corr, desc in scenarios:
        print(f"[MockESP32] Bắn kịch bản: {desc} ({os.path.basename(img_path)})")
        await server.trigger_scenario_event(img_path, lane=lane, db=db, corr=corr)
        await asyncio.sleep(0.6)


async def interactive_loop(server: MockESP32Server):
    print("\nPhím tắt Mock ESP32:")
    print("  [0] empty (làn 2) | [1] lane1 | [2] lane2 | [3] lane3 | [m] multi (làn 2)")
    print("  [d] ngắt WebSocket test auto-reconnect | [q] thoát\n")
    loop = asyncio.get_running_loop()
    while True:
        cmd = (await loop.run_in_executor(None, input, "Lệnh [0/1/2/3/m/d/q]: ")).strip().lower()
        if cmd == "q":
            break
        elif cmd == "0":
            await server.trigger_scenario_event(pick_sample("dataset/images/empty_*.jpg"), lane=2, db=84.0, corr=0.40)
        elif cmd == "1":
            await server.trigger_scenario_event(pick_sample("dataset/images/lane1_*.jpg"), lane=1, db=91.0, corr=0.85)
        elif cmd == "2":
            await server.trigger_scenario_event(pick_sample("dataset/images/lane2_*.jpg"), lane=2, db=93.5, corr=0.87)
        elif cmd == "3":
            await server.trigger_scenario_event(pick_sample("dataset/images/lane3_*.jpg"), lane=3, db=90.2, corr=0.82)
        elif cmd == "m":
            await server.trigger_scenario_event(pick_sample("dataset/images/multi_*.jpg"), lane=2, db=95.5, corr=0.89)
        elif cmd == "d":
            print("[MockESP32] Đang ngắt kết nối WS để test reconnect...")
            await server.force_disconnect_clients()


async def main_async():
    parser = argparse.ArgumentParser(description="Mock ESP32-S3 server cho Nhóm 2")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--http-port", type=int, default=8080)
    parser.add_argument("--ws-port", type=int, default=8081)
    parser.add_argument("--scenario", action="store_true", help="Tự động bắn 4 kịch bản rồi giữ server")
    args = parser.parse_args()

    server = MockESP32Server(args.host, args.http_port, args.ws_port)
    await server.start()
    try:
        if args.scenario:
            await run_scenarios(server)
            print("[MockESP32] Đã bắn xong 4 kịch bản. Nhấn Ctrl+C để thoát.")
            while True:
                await asyncio.sleep(1)
        else:
            await interactive_loop(server)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()


if __name__ == "__main__":
    asyncio.run(main_async())

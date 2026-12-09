"""
edge_server.py: Dịch vụ cầu nối Realtime Acoustic-Vision Fusion (Nhóm 2).
- Kết nối WebSocket :81 và HTTP :80 tới ESP32-S3 (tự động reconnect + đồng bộ /config).
- Chạy AI (ONNX/PyTorch/Fallback) đối chiếu phương tiện với làn TDoA để lọc cảnh báo giả.
- Lưu bằng chứng (raw.jpg, hud.jpg, crop.jpg, audio.wav) vào thư mục evidence/ và SQLite.
- Gửi cảnh báo Telegram trực tiếp từ Edge (không lộ token xuống trình duyệt).
- Phục vụ Web Dashboard tra cứu lịch sử tại http://127.0.0.1:8000/.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import os
import sqlite3
import cv2
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
import numpy as np
import uvicorn
import websockets

from detect_violator import LANE_1_MAX_PCT, LANE_2_MAX_PCT, VehicleDetector, run_fusion

load_dotenv()

EVIDENCE_DIR = os.path.abspath("evidence")
DB_PATH = os.path.join(EVIDENCE_DIR, "violations.db")


def load_telegram_settings():
    """Đọc cấu hình Telegram từ biến môi trường hoặc telegram_config.json."""
    cfg = {"bot_token": "", "chat_id": "", "auto_send": False}
    json_path = "telegram_config.json"
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            cfg["bot_token"] = str(data.get("bot_token", "") or "")
            cfg["chat_id"] = str(data.get("chat_id", "") or "")
            cfg["auto_send"] = bool(data.get("auto_send", False))
        except Exception as e:
            print(f"[Telegram] Lỗi đọc telegram_config.json: {e}")

    if os.getenv("TELEGRAM_BOT_TOKEN"):
        cfg["bot_token"] = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if os.getenv("TELEGRAM_CHAT_ID"):
        cfg["chat_id"] = os.getenv("TELEGRAM_CHAT_ID", "")
    if os.getenv("TELEGRAM_AUTO_SEND"):
        cfg["auto_send"] = os.getenv("TELEGRAM_AUTO_SEND", "").lower() in ("1", "true", "yes")
    return cfg


def init_db(db_path=DB_PATH):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            esp_event_id INTEGER,
            created_at TEXT NOT NULL,
            max_db REAL,
            db1 REAL,
            db2 REAL,
            tdoa_us REAL,
            pos_cm REAL,
            pos_pct REAL,
            tdoa_lane INTEGER,
            corr REAL,
            vehicles_count INTEGER,
            is_violation INTEGER,
            inference_ms REAL,
            backend TEXT,
            raw_path TEXT,
            hud_path TEXT,
            crop_path TEXT,
            audio_path TEXT,
            telegram_sent INTEGER DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


async def _post_telegram_file(client: httpx.AsyncClient, endpoint: str, data: dict, field: str, filename: str, abs_path: str, mime: str):
    """Đọc file bằng chứng trên thread pool và upload lên Telegram Bot API."""
    content = await asyncio.to_thread(lambda: open(abs_path, "rb").read())
    res = await client.post(endpoint, data=data, files={field: (filename, content, mime)})
    res.raise_for_status()


async def send_telegram_evidence(row_dict, tg_cfg):
    """Gửi song song ảnh HUD, ảnh crop và file WAV 3s lên Telegram Bot API."""
    token = tg_cfg.get("bot_token", "").strip()
    chat_id = tg_cfg.get("chat_id", "").strip()
    if not token or not chat_id:
        return False, "Chưa cấu hình bot_token hoặc chat_id"

    base_api = f"https://api.telegram.org/bot{token}"
    caption = (
        f"[VI PHẠM TIẾNG ỒN] Làn {row_dict['tdoa_lane']} | "
        f"{row_dict['max_db']:.1f} dB | Vị trí {row_dict['pos_cm']:.1f} cm "
        f"({row_dict['pos_pct']:.1f}%)\nThời gian: {row_dict['created_at']}"
    )

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            tasks = []
            hud_rel = row_dict.get("hud_path")
            if hud_rel:
                hud_abs = os.path.join(EVIDENCE_DIR, hud_rel)
                if os.path.exists(hud_abs):
                    tasks.append(
                        _post_telegram_file(
                            client,
                            f"{base_api}/sendPhoto",
                            {"chat_id": chat_id, "caption": caption},
                            "photo",
                            "hud.jpg",
                            hud_abs,
                            "image/jpeg",
                        )
                    )

            crop_rel = row_dict.get("crop_path")
            if crop_rel:
                crop_abs = os.path.join(EVIDENCE_DIR, crop_rel)
                if os.path.exists(crop_abs):
                    tasks.append(
                        _post_telegram_file(
                            client,
                            f"{base_api}/sendPhoto",
                            {"chat_id": chat_id, "caption": "Ảnh cắt phương tiện vi phạm"},
                            "photo",
                            "crop.jpg",
                            crop_abs,
                            "image/jpeg",
                        )
                    )

            audio_rel = row_dict.get("audio_path")
            if audio_rel:
                audio_abs = os.path.join(EVIDENCE_DIR, audio_rel)
                if os.path.exists(audio_abs):
                    tasks.append(
                        _post_telegram_file(
                            client,
                            f"{base_api}/sendAudio",
                            {"chat_id": chat_id, "title": "evidence_3s.wav"},
                            "audio",
                            "evidence_3s.wav",
                            audio_abs,
                            "audio/wav",
                        )
                    )

            if tasks:
                await asyncio.gather(*tasks)
        return True, "Đã gửi Telegram thành công"
    except Exception as e:
        return False, f"Lỗi gửi Telegram: {e}"


class ESP32Bridge:
    """Quản lý kết nối WebSocket/HTTP tới ESP32, xử lý Fusion và lưu SQLite."""

    def __init__(self, esp32_ip, http_port, ws_port, rotate_270, detector, db_conn, tg_cfg):
        self.esp32_ip = esp32_ip
        self.http_port = http_port
        self.ws_port = ws_port
        self.rotate_270 = rotate_270
        self.detector = detector
        self.db_conn = db_conn
        self.db_lock = asyncio.Lock()
        self.tg_cfg = tg_cfg

        self.connected = False
        self.reconnect_count = 0
        self.last_error = ""
        self.config = {
            "width": 30.0,
            "thresh": 75.0,
            "lane1_pct": LANE_1_MAX_PCT,
            "lane2_pct": LANE_2_MAX_PCT,
            "cooldown_ms": 3000,
        }
        self.pending_events = {}  # esp_event_id -> {"row_id": int, "dir_rel": str, "is_violation": int}
        self.last_row_id = None
        self._stop_event = asyncio.Event()

    @property
    def http_base(self):
        return f"http://{self.esp32_ip}:{self.http_port}"

    @property
    def ws_url(self):
        return f"ws://{self.esp32_ip}:{self.ws_port}/"

    def _apply_config(self, cfg):
        if not isinstance(cfg, dict):
            return
        key_map = {
            "width": ("width", "roadWidth"),
            "thresh": ("thresh", "thresholdDb"),
            "lane1_pct": ("lane1_pct", "lane1Pct"),
            "lane2_pct": ("lane2_pct", "lane2Pct"),
            "cooldown_ms": ("cooldown_ms", "cooldownMs"),
        }
        for target_key, aliases in key_map.items():
            for alias in aliases:
                if alias in cfg and cfg[alias] is not None:
                    self.config[target_key] = (
                        int(cfg[alias]) if target_key == "cooldown_ms" else float(cfg[alias])
                    )
                    break

    async def sync_config(self, client: httpx.AsyncClient):
        try:
            res = await client.get(f"{self.http_base}/config", timeout=5.0)
            if res.status_code == 200:
                data = res.json()
                self._apply_config(data.get("config", data))
                print(
                    f"[Bridge] Đồng bộ cấu hình làn: L1<{self.config['lane1_pct']}%, "
                    f"L2<{self.config['lane2_pct']}%"
                )
        except Exception as e:
            print(f"[Bridge] Không lấy được /config ({e}), dùng mặc định.")

    async def handle_event(self, ev: dict, client: httpx.AsyncClient):
        esp_event_id = int(ev.get("id", 0))
        tdoa_lane = int(ev.get("lane", 2))
        max_db = float(ev.get("db", 0.0))
        db1 = float(ev.get("m1", 0.0))
        db2 = float(ev.get("m2", 0.0))
        tdoa_us = float(ev.get("tdoa", 0.0))
        pos_cm = float(ev.get("pos", 0.0))
        pos_pct = float(ev.get("pct", 0.0))
        corr = float(ev["corr"]) if "corr" in ev and ev["corr"] is not None else None

        now = datetime.now()
        day_dir = now.strftime("%Y%m%d")
        time_tag = now.strftime("%H%M%S")
        folder_name = f"evt_{esp_event_id}_{time_tag}_{now.microsecond // 1000:03d}"
        rel_dir = f"{day_dir}/{folder_name}"
        abs_dir = os.path.join(EVIDENCE_DIR, day_dir, folder_name)
        os.makedirs(abs_dir, exist_ok=True)

        img_res = await client.get(f"{self.http_base}/photo.jpg", timeout=10.0)
        img_res.raise_for_status()
        nparr = np.frombuffer(img_res.content, np.uint8)
        raw_img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if raw_img is None:
            raise ValueError("Không giải mã được JPEG từ ESP32")

        raw_rel = f"{rel_dir}/raw.jpg"
        cv2.imwrite(os.path.join(abs_dir, "raw.jpg"), raw_img)

        fusion = await asyncio.to_thread(
            run_fusion,
            raw_img,
            tdoa_lane,
            max_db,
            self.config["lane1_pct"],
            self.config["lane2_pct"],
            0.35,
            corr,
            self.rotate_270,
            self.detector,
        )

        hud_rel = f"{rel_dir}/hud.jpg"
        cv2.imwrite(os.path.join(abs_dir, "hud.jpg"), fusion["annotated_img"])

        crop_rel = None
        if fusion["violator_crop"] is not None and fusion["violator_crop"].size > 0:
            crop_rel = f"{rel_dir}/crop.jpg"
            cv2.imwrite(os.path.join(abs_dir, "crop.jpg"), fusion["violator_crop"])

        is_violation = 1 if fusion["has_match"] else 0
        created_at = now.strftime("%Y-%m-%d %H:%M:%S")

        async with self.db_lock:
            cur = self.db_conn.execute(
                """
                INSERT INTO events (
                    esp_event_id, created_at, max_db, db1, db2, tdoa_us, pos_cm, pos_pct,
                    tdoa_lane, corr, vehicles_count, is_violation, inference_ms, backend,
                    raw_path, hud_path, crop_path, audio_path, telegram_sent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                """,
                (
                    esp_event_id,
                    created_at,
                    max_db,
                    db1,
                    db2,
                    tdoa_us,
                    pos_cm,
                    pos_pct,
                    tdoa_lane,
                    corr,
                    len(fusion["vehicles"]),
                    is_violation,
                    fusion["inference_ms"],
                    fusion["backend"],
                    raw_rel,
                    hud_rel,
                    crop_rel,
                ),
            )
            self.db_conn.commit()
            row_id = cur.lastrowid

        self.last_row_id = row_id
        self.pending_events[esp_event_id] = {
            "row_id": row_id,
            "rel_dir": rel_dir,
            "abs_dir": abs_dir,
            "is_violation": is_violation,
        }

        status_lbl = "VI PHẠM THẬT" if is_violation else "NHIỄU / CẢNH BÁO GIẢ"
        print(
            f"[Fusion] Event #{esp_event_id} (DB #{row_id}): Làn {tdoa_lane} | "
            f"{max_db:.1f} dB | Xe={len(fusion['vehicles'])} | {status_lbl} ({fusion['inference_ms']} ms)"
        )

    async def handle_audio_ready(self, msg: dict, client: httpx.AsyncClient):
        esp_event_id = int(msg.get("id", 0))
        info = self.pending_events.pop(esp_event_id, None)
        row_id = info["row_id"] if info else self.last_row_id
        if not row_id:
            return

        if info:
            rel_dir = info["rel_dir"]
            abs_dir = info["abs_dir"]
        else:
            async with self.db_lock:
                r = self.db_conn.execute("SELECT hud_path FROM events WHERE id=?", (row_id,)).fetchone()
            if not r or not r["hud_path"]:
                return
            rel_dir = os.path.dirname(r["hud_path"])
            abs_dir = os.path.join(EVIDENCE_DIR, rel_dir)

        # Nhường trình duyệt tải /audio.wav trước để tránh tranh chấp cổng 80 trên ESP32
        await asyncio.sleep(0.25)
        wav_res = await client.get(f"{self.http_base}/audio.wav", timeout=15.0)
        wav_res.raise_for_status()
        audio_rel = f"{rel_dir}/audio.wav"
        with open(os.path.join(abs_dir, "audio.wav"), "wb") as f:
            f.write(wav_res.content)

        async with self.db_lock:
            self.db_conn.execute("UPDATE events SET audio_path=? WHERE id=?", (audio_rel, row_id))
            self.db_conn.commit()
            row = self.db_conn.execute("SELECT * FROM events WHERE id=?", (row_id,)).fetchone()
            row_dict = dict(row) if row else None

        print(f"[Audio] Đã lưu {audio_rel} ({len(wav_res.content)} bytes) cho DB #{row_id}")

        if row_dict and row_dict["is_violation"] == 1 and self.tg_cfg.get("auto_send"):
            asyncio.create_task(self._send_telegram_background(row_id, row_dict))

    async def _send_telegram_background(self, row_id: int, row_dict: dict):
        ok, msg_tg = await send_telegram_evidence(row_dict, self.tg_cfg)
        if ok:
            async with self.db_lock:
                self.db_conn.execute("UPDATE events SET telegram_sent=1 WHERE id=?", (row_id,))
                self.db_conn.commit()
        print(f"[Telegram] {msg_tg}")

    async def run(self):
        backoff = 1.0
        async with httpx.AsyncClient() as client:
            while not self._stop_event.is_set():
                try:
                    print(f"[Bridge] Đang kết nối tới {self.ws_url} ...")
                    async with websockets.connect(self.ws_url, ping_interval=15, ping_timeout=10) as ws:
                        self.connected = True
                        self.last_error = ""
                        backoff = 1.0
                        print(f"[Bridge] Đã kết nối WebSocket ESP32 thành công!")
                        await self.sync_config(client)

                        async for raw_msg in ws:
                            if self._stop_event.is_set():
                                break
                            try:
                                data = json.loads(raw_msg)
                            except Exception:
                                continue

                            if "config" in data:
                                self._apply_config(data["config"])
                            elif "event" in data:
                                await self.handle_event(data["event"], client)
                            elif "audio_ready" in data:
                                await self.handle_audio_ready(data, client)
                    if not self._stop_event.is_set():
                        self.connected = False
                        self.reconnect_count += 1
                        print(f"[Bridge] Kết nối WS đã đóng. Thử lại sau {backoff:.0f}s...")
                        await asyncio.sleep(backoff)
                        backoff = min(5.0, backoff * 2.0)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    self.connected = False
                    self.reconnect_count += 1
                    self.last_error = str(e)
                    print(f"[Bridge] Mất kết nối ({e}). Thử lại sau {backoff:.0f}s...")
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(5.0, backoff * 2.0)

    def stop(self):
        self._stop_event.set()


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Edge AI Fusion Dashboard - Giám Sát Tiếng Ồn</title>
  <style>
    :root { --bg: #0b1120; --card: #131c31; --border: #24324d; --text: #e2e8f0; --dim: #94a3b8; --accent: #38bdf8; --danger: #ef4444; --ok: #10b981; --warn: #f59e0b; }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); padding: 20px; }
    .container { max-width: 1280px; margin: 0 auto; }
    header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 20px; padding-bottom: 14px; border-bottom: 1px solid var(--border); }
    h1 { margin: 0; font-size: 1.35rem; color: var(--accent); }
    .badges { display: flex; gap: 8px; flex-wrap: wrap; }
    .badge { padding: 5px 10px; border-radius: 999px; font-size: 0.8rem; font-weight: 600; background: var(--card); border: 1px solid var(--border); }
    .badge.on { color: var(--ok); border-color: var(--ok); }
    .badge.off { color: var(--danger); border-color: var(--danger); }
    .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; margin-bottom: 20px; }
    .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
    .stat-label { font-size: 0.8rem; color: var(--dim); margin-bottom: 6px; }
    .stat-val { font-size: 1.6rem; font-weight: 700; }
    .toolbar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }
    .btn { background: var(--card); color: var(--text); border: 1px solid var(--border); padding: 7px 14px; border-radius: 8px; cursor: pointer; font-size: 0.85rem; }
    .btn.active, .btn:hover { border-color: var(--accent); color: var(--accent); }
    .list { display: grid; gap: 14px; }
    .event-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; display: grid; grid-template-columns: 320px 1fr; gap: 16px; }
    @media (max-width: 820px) { .event-card { grid-template-columns: 1fr; } }
    .event-card img.hud { width: 100%; border-radius: 8px; border: 1px solid var(--border); }
    .meta { display: flex; flex-direction: column; gap: 8px; }
    .meta-top { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }
    .pill { padding: 3px 9px; border-radius: 6px; font-size: 0.78rem; font-weight: 700; }
    .pill.viol { background: rgba(239,68,68,.18); color: #fca5a5; border: 1px solid var(--danger); }
    .pill.false { background: rgba(245,158,11,.15); color: #fcd34d; border: 1px solid var(--warn); }
    .grid-info { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; font-size: 0.85rem; color: var(--dim); }
    .grid-info b { color: var(--text); }
    .crop-wrap { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 4px; }
    .crop-wrap img { max-height: 90px; border-radius: 6px; border: 1px solid var(--border); }
    audio { height: 34px; width: 280px; max-width: 100%; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>Edge AI Acoustic-Vision Fusion Dashboard</h1>
      <div class="badges">
        <span id="wsBadge" class="badge off">ESP32: Đang kết nối...</span>
        <span id="aiBadge" class="badge">Backend: --</span>
        <span id="laneBadge" class="badge">Làn: --</span>
      </div>
    </header>
    <div class="stats">
      <div class="stat-card"><div class="stat-label">Tổng sự kiện âm thanh</div><div id="stTotal" class="stat-val">0</div></div>
      <div class="stat-card"><div class="stat-label">Vi phạm đã xác nhận</div><div id="stViol" class="stat-val" style="color:var(--danger)">0</div></div>
      <div class="stat-card"><div class="stat-label">Cảnh báo giả đã lọc</div><div id="stFalse" class="stat-val" style="color:var(--ok)">0 (0%)</div></div>
      <div class="stat-card"><div class="stat-label">Độ trễ AI trung bình</div><div id="stMs" class="stat-val" style="color:var(--accent)">0 ms</div></div>
    </div>
    <div class="toolbar">
      <div>
        <button class="btn active" onclick="setFilter('all', this)">Tất cả</button>
        <button class="btn" onclick="setFilter('violation', this)">Vi phạm thật</button>
        <button class="btn" onclick="setFilter('false_alarm', this)">Nhiễu đã lọc</button>
      </div>
      <button class="btn" onclick="refreshAll()">↻ Làm mới</button>
    </div>
    <div id="eventList" class="list"></div>
  </div>
  <script>
    let currentFilter = 'all';
    let lastEventsKey = '';
    function setFilter(f, btn) {
      currentFilter = f;
      lastEventsKey = '';
      document.querySelectorAll('.toolbar .btn').forEach(b => b.classList.remove('active'));
      if (btn) btn.classList.add('active');
      loadEvents(true);
    }
    async function sendTg(id) {
      const res = await fetch('/api/events/' + id + '/telegram', { method: 'POST' });
      const data = await res.json();
      alert(data.message || (data.ok ? 'Đã gửi Telegram' : 'Gửi thất bại'));
      refreshAll();
    }
    async function loadStatus() {
      const [st, stats] = await Promise.all([
        fetch('/api/status').then(r => r.json()),
        fetch('/api/stats').then(r => r.json())
      ]);
      const wsB = document.getElementById('wsBadge');
      wsB.textContent = st.connected ? 'ESP32: Đã kết nối' : 'ESP32: Mất kết nối (' + st.reconnect_count + ')';
      wsB.className = 'badge ' + (st.connected ? 'on' : 'off');
      document.getElementById('aiBadge').textContent = 'AI: ' + st.backend;
      document.getElementById('laneBadge').textContent = 'Làn: ' + st.config.lane1_pct + '% / ' + st.config.lane2_pct + '%';
      document.getElementById('stTotal').textContent = stats.total;
      document.getElementById('stViol').textContent = stats.violations;
      document.getElementById('stFalse').textContent = stats.false_alarms + ' (' + stats.false_alarm_rate_pct + '%)';
      document.getElementById('stMs').textContent = stats.avg_inference_ms + ' ms';
    }
    async function loadEvents(force = false) {
      const list = document.getElementById('eventList');
      if (!force && Array.from(list.querySelectorAll('audio')).some(a => !a.paused && !a.ended)) {
        return;
      }
      const rows = await fetch('/api/events?filter=' + currentFilter).then(r => r.json());
      const nextKey = currentFilter + ':' + JSON.stringify(rows);
      if (!force && nextKey === lastEventsKey) {
        return;
      }
      lastEventsKey = nextKey;
      if (!rows.length) { list.innerHTML = '<div class="stat-card">Chưa có sự kiện nào.</div>'; return; }
      list.innerHTML = rows.map(ev => `
        <div class="event-card">
          <img class="hud" src="/evidence/${ev.hud_path}" alt="HUD">
          <div class="meta">
            <div class="meta-top">
              <span class="pill ${ev.is_violation ? 'viol' : 'false'}">
                ${ev.is_violation ? 'VI PHẠM THẬT' : 'NHIỄU / CẢNH BÁO GIẢ'}
              </span>
              <span style="font-size:0.82rem;color:var(--dim)">#${ev.id} (ESP #${ev.esp_event_id}) • ${ev.created_at}</span>
            </div>
            <div class="grid-info">
              <div>Làn TDoA: <b>Làn ${ev.tdoa_lane}</b></div>
              <div>Mức ồn: <b>${ev.max_db.toFixed(1)} dB</b></div>
              <div>Vị trí: <b>${ev.pos_cm.toFixed(1)} cm (${ev.pos_pct.toFixed(1)}%)</b></div>
              <div>Độ tin cậy corr: <b>${ev.corr !== null ? ev.corr.toFixed(2) : 'N/A'}</b></div>
              <div>Số xe phát hiện: <b>${ev.vehicles_count}</b></div>
              <div>Suy luận AI: <b>${ev.inference_ms} ms (${ev.backend})</b></div>
            </div>
            <div class="crop-wrap">
              ${ev.crop_path ? `<img src="/evidence/${ev.crop_path}" alt="Crop">` : ''}
              ${ev.audio_path ? `<audio controls src="/evidence/${ev.audio_path}"></audio>` : '<span style="font-size:0.82rem;color:var(--warn)">Đang chờ file WAV 3s...</span>'}
              <button class="btn" onclick="sendTg(${ev.id})">${ev.telegram_sent ? '✓ Đã gửi Telegram' : '📤 Gửi Telegram'}</button>
            </div>
          </div>
        </div>
      `).join('');
    }
    function refreshAll() { loadStatus(); loadEvents(); }
    refreshAll();
    setInterval(refreshAll, 3000);
  </script>
</body>
</html>
"""


def create_app(esp32_ip="192.168.4.1", http_port=80, ws_port=81, rotate_270=True):
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    db_conn = init_db(DB_PATH)
    detector = VehicleDetector()
    tg_cfg = load_telegram_settings()
    bridge = ESP32Bridge(esp32_ip, http_port, ws_port, rotate_270, detector, db_conn, tg_cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(bridge.run())
        try:
            yield
        finally:
            bridge.stop()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            db_conn.close()

    app = FastAPI(title="Detect Noise ESP32 - Edge Fusion Server", lifespan=lifespan)
    app.mount("/evidence", StaticFiles(directory=EVIDENCE_DIR), name="evidence")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return DASHBOARD_HTML

    @app.get("/api/status")
    async def api_status():
        return {
            "connected": bridge.connected,
            "reconnect_count": bridge.reconnect_count,
            "last_error": bridge.last_error,
            "backend": detector.backend,
            "esp32_ws": bridge.ws_url,
            "config": bridge.config,
            "telegram_configured": bool(tg_cfg.get("bot_token") and tg_cfg.get("chat_id")),
        }

    @app.get("/api/stats")
    async def api_stats():
        async with bridge.db_lock:
            row = db_conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN is_violation = 1 THEN 1 ELSE 0 END), 0) AS violations,
                    COALESCE(SUM(CASE WHEN is_violation = 0 THEN 1 ELSE 0 END), 0) AS false_alarms,
                    COALESCE(AVG(inference_ms), 0.0) AS avg_ms
                FROM events
                """
            ).fetchone()
        total = int(row["total"])
        false_alarms = int(row["false_alarms"])
        rate = round((false_alarms / total) * 100.0, 1) if total > 0 else 0.0
        return {
            "total": total,
            "violations": int(row["violations"]),
            "false_alarms": false_alarms,
            "false_alarm_rate_pct": rate,
            "avg_inference_ms": round(float(row["avg_ms"]), 2),
        }

    @app.get("/api/events")
    async def api_events(filter: str = Query("all"), limit: int = Query(50, ge=1, le=200)):
        where = ""
        if filter == "violation":
            where = "WHERE is_violation = 1"
        elif filter == "false_alarm":
            where = "WHERE is_violation = 0"
        async with bridge.db_lock:
            rows = db_conn.execute(
                f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/events/{event_id}/telegram")
    async def api_send_telegram(event_id: int):
        async with bridge.db_lock:
            row = db_conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy sự kiện")
        ok, msg = await send_telegram_evidence(dict(row), tg_cfg)
        if ok:
            async with bridge.db_lock:
                db_conn.execute("UPDATE events SET telegram_sent=1 WHERE id=?", (event_id,))
                db_conn.commit()
        return JSONResponse({"ok": ok, "message": msg})

    return app


def parse_args():
    parser = argparse.ArgumentParser(description="Edge AI Fusion Server cho Detect_noise_ESP32")
    parser.add_argument("--esp32-ip", default=os.getenv("ESP32_IP", "192.168.4.1"))
    parser.add_argument("--esp32-http-port", type=int, default=int(os.getenv("ESP32_HTTP_PORT", "80")))
    parser.add_argument("--esp32-ws-port", type=int, default=int(os.getenv("ESP32_WS_PORT", "81")))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-rotate", action="store_true", help="Không xoay ảnh 270° (dùng khi test ảnh đã xoay sẵn)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    application = create_app(
        esp32_ip=args.esp32_ip,
        http_port=args.esp32_http_port,
        ws_port=args.esp32_ws_port,
        rotate_270=not args.no_rotate,
    )
    uvicorn.run(application, host=args.host, port=args.port)

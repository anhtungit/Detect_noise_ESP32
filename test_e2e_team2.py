"""
test_e2e_team2.py: Kiểm thử tự động toàn bộ luồng Nhóm 2 không cần ESP32 thật:
1. Stratified train/val split (5 nhóm ảnh).
2. Khởi chạy MockESP32 + EdgeServer (--no-rotate).
3. Bắn 4 kịch bản (empty, lane1, lane3, multi) + test ngắt WS auto-reconnect.
4. Kiểm chứng SQLite, thư mục evidence (hud.jpg, crop.jpg, audio.wav), API /api/stats & /api/events.
"""

import asyncio
import glob
import os
import shutil
import subprocess
import sys
import httpx
import uvicorn

from edge_server import EVIDENCE_DIR, create_app
from mock_esp32 import MockESP32Server, pick_sample


async def run_e2e():
    # Dọn dữ liệu evidence cũ để test sạch
    if os.path.exists(EVIDENCE_DIR):
        shutil.rmtree(EVIDENCE_DIR)

    print("[1/4] Kiểm tra train_yolo.py --split-only (Stratified Split)...")
    res = subprocess.run([sys.executable, "train_yolo.py", "--split-only"], capture_output=True, text=True)
    assert res.returncode == 0, f"Split thất bại: {res.stderr}"
    print(res.stdout.strip())

    val_imgs = glob.glob("dataset/val/images/*.jpg")
    val_prefixes = {os.path.basename(p).split("_")[0] for p in val_imgs}
    assert val_prefixes == {"empty", "lane1", "lane2", "lane3", "multi"}, f"Thiếu nhóm trong val: {val_prefixes}"

    print("\n[2/4] Khởi chạy MockESP32 (:18080/:18081) và EdgeServer (:18000)...")
    mock = MockESP32Server(host="127.0.0.1", http_port=18080, ws_port=18081)
    await mock.start()

    app = create_app(esp32_ip="127.0.0.1", http_port=18080, ws_port=18081, rotate_270=False)
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=18000, log_level="warning")
    uv_server = uvicorn.Server(uv_config)
    server_task = asyncio.create_task(uv_server.serve())

    try:
        # Chờ MockESP32 nhận kết nối từ EdgeServer
        for _ in range(50):
            if mock.state.clients:
                break
            await asyncio.sleep(0.1)
        assert mock.state.clients, "EdgeServer không kết nối được tới MockESP32!"

        print("\n[3/4] Bắn 4 kịch bản kiểm thử + test auto-reconnect...")
        scenarios = [
            (pick_sample("dataset/images/empty_*.jpg"), 2, 85.0, 0.42),
            (pick_sample("dataset/images/lane1_*.jpg"), 1, 91.2, 0.85),
            (pick_sample("dataset/images/lane3_*.jpg"), 3, 89.8, 0.81),
            (pick_sample("dataset/images/multi_*.jpg"), 2, 95.4, 0.88),
        ]
        for img_path, lane, db, corr in scenarios:
            await mock.trigger_scenario_event(img_path, lane=lane, db=db, corr=corr, wav_delay=0.25)
            await asyncio.sleep(0.35)

        # Test ngắt kết nối WS và kiểm tra tự động nối lại
        await mock.force_disconnect_clients()
        reconnected = False
        for _ in range(50):
            if mock.state.clients:
                reconnected = True
                break
            await asyncio.sleep(0.1)
        assert reconnected, "EdgeServer không tự reconnect sau khi mất WebSocket!"

        print("\n[4/4] Xác minh kết quả qua REST API & ổ đĩa...")
        async with httpx.AsyncClient(timeout=5.0) as client:
            home = await client.get("http://127.0.0.1:18000/")
            assert home.status_code == 200, f"Dashboard trả về {home.status_code}"

            status = (await client.get("http://127.0.0.1:18000/api/status")).json()
            stats = (await client.get("http://127.0.0.1:18000/api/stats")).json()
            events = (await client.get("http://127.0.0.1:18000/api/events")).json()

        assert status["connected"] is True, "Trạng thái connected phải True"
        assert status["reconnect_count"] >= 1, "reconnect_count phải >= 1 sau test ngắt kết nối"
        assert stats["total"] == 4, f"Kỳ vọng 4 sự kiện, nhận được {stats['total']}"
        assert stats["false_alarms"] == 1, f"Kỳ vọng 1 cảnh báo giả (empty), nhận được {stats['false_alarms']}"
        assert stats["violations"] == 3, f"Kỳ vọng 3 vi phạm thật, nhận được {stats['violations']}"

        for ev in events:
            assert ev["hud_path"] and os.path.exists(os.path.join(EVIDENCE_DIR, ev["hud_path"])), "Thiếu hud.jpg"
            assert ev["audio_path"] and os.path.exists(os.path.join(EVIDENCE_DIR, ev["audio_path"])), "Thiếu audio.wav"
            if ev["is_violation"] == 1:
                assert ev["crop_path"] and os.path.exists(os.path.join(EVIDENCE_DIR, ev["crop_path"])), "Thiếu crop.jpg"

        print("\n" + "=" * 60)
        print("  KẾT QUẢ KIỂM THỬ E2E NHÓM 2: PASS 100%")
        print("=" * 60)
        print(f"  • Backend AI         : {status['backend']}")
        print(f"  • Tổng sự kiện       : {stats['total']}")
        print(f"  • Vi phạm thật       : {stats['violations']}")
        print(f"  • Cảnh báo giả đã lọc: {stats['false_alarms']} ({stats['false_alarm_rate_pct']}%)")
        print(f"  • Auto-reconnect     : OK (reconnect_count={status['reconnect_count']})")
        print(f"  • Độ trễ AI TB       : {stats['avg_inference_ms']} ms")
        print("=" * 60)
    finally:
        uv_server.should_exit = True
        await server_task
        await mock.stop()


if __name__ == "__main__":
    asyncio.run(run_e2e())

"""
detect_violator.py: Module AI thị giác máy tính phát hiện xe ở làn vượt ngưỡng tiếng ồn.
Hỗ trợ 2 backend: ONNX Runtime (models/best.onnx) và PyTorch (models/best.pt),
kèm fallback trừ nền OpenCV khi chạy ở môi trường chưa cài AI runtime.
"""

import glob
import os
import time
import cv2
import numpy as np

# Ranh giới 3 làn mặc định (đồng bộ với include/config.h của ESP32)
LANE_1_MAX_PCT = 38.5
LANE_2_MAX_PCT = 74.0
ROAD_TOP_Y_RATIO = 0.28


def get_lane_id(x_center, img_width, lane1_max_pct=LANE_1_MAX_PCT, lane2_max_pct=LANE_2_MAX_PCT):
    """Xác định làn đường (1, 2, 3) dựa trên tọa độ tâm X của xe và ranh giới động."""
    pct = (x_center / float(img_width)) * 100.0
    if pct < lane1_max_pct:
        return 1, "LAN 1 (TRAI)", pct
    elif pct > lane2_max_pct:
        return 3, "LAN 3 (PHAI)", pct
    else:
        return 2, "LAN 2 (GIUA)", pct


def _letterbox(img, new_shape=(320, 320), color=(114, 114, 114)):
    """Resize giữ tỉ lệ và padding letterbox chuẩn YOLO."""
    h, w = img.shape[:2]
    r = min(new_shape[0] / h, new_shape[1] / w)
    new_unpad = (int(round(w * r)), int(round(h * r)))
    dw = (new_shape[1] - new_unpad[0]) / 2.0
    dh = (new_shape[0] - new_unpad[1]) / 2.0

    if (w, h) != new_unpad:
        img = cv2.resize(img, new_unpad, interpolation=cv2.INTER_LINEAR)

    top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
    left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
    img = cv2.copyMakeBorder(img, top, bottom, left, right, cv2.BORDER_CONSTANT, value=color)
    return img, r, (dw, dh)


class VehicleDetector:
    """Bộ phát hiện phương tiện ưu tiên ONNX Runtime -> PyTorch -> Fallback trừ nền."""

    def __init__(self, onnx_path="models/best.onnx", pt_path="models/best.pt", imgsz=320):
        self.onnx_path = onnx_path
        self.pt_path = pt_path
        self.imgsz = imgsz
        self.backend = "none"
        self.session = None
        self.input_name = None
        self.pt_model = None
        self.bg_ref_gray = None
        self._load_backend()

    def _load_backend(self):
        # 1. Ưu tiên ONNX Runtime
        if os.path.exists(self.onnx_path):
            try:
                import onnxruntime as ort

                self.session = ort.InferenceSession(
                    self.onnx_path, providers=["CPUExecutionProvider"]
                )
                self.input_name = self.session.get_inputs()[0].name
                self.backend = "onnx"
                print(f"[AI] Đã nạp mô hình ONNX: {self.onnx_path}")
                return
            except Exception as e:
                print(f"[Cảnh báo] Không nạp được ONNX ({e}), thử PyTorch...")

        # 2. Fallback PyTorch (ultralytics)
        if os.path.exists(self.pt_path):
            try:
                from ultralytics import YOLO

                self.pt_model = YOLO(self.pt_path)
                self.backend = "pytorch"
                print(f"[AI] Đã nạp mô hình PyTorch: {self.pt_path}")
                return
            except Exception as e:
                print(f"[Cảnh báo] Không nạp được PyTorch ({e}), thử fallback trừ nền...")

        # 3. Fallback trừ nền OpenCV (dành cho môi trường chưa cài torch/onnxruntime)
        empty_files = sorted(glob.glob(os.path.join("dataset", "images", "empty_*.jpg")))
        if empty_files:
            refs = []
            for p in empty_files[:5]:
                im = cv2.imread(p)
                if im is not None:
                    refs.append(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY))
            if refs:
                self.bg_ref_gray = np.median(np.stack(refs, axis=0), axis=0).astype(np.uint8)
                self.backend = "fallback_bg"
                print("[AI] Dùng fallback trừ nền OpenCV (chưa có onnxruntime/ultralytics).")
                return

        print("[Cảnh báo] Không có backend AI khả dụng; detect() sẽ trả danh sách rỗng.")

    def _detect_onnx(self, img, conf_thresh, iou_thresh=0.45):
        h, w = img.shape[:2]
        padded, ratio, (dw, dh) = _letterbox(img, (self.imgsz, self.imgsz))
        rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        blob = np.transpose(rgb, (2, 0, 1))[None, ...]

        preds = self.session.run(None, {self.input_name: blob})[0]
        # YOLOv8 output: [1, 4 + nc, N] -> [N, 4 + nc]
        if preds.ndim == 3:
            preds = preds[0]
        if preds.shape[0] < preds.shape[1]:
            preds = preds.T

        boxes_xywh = []
        scores = []
        for row in preds:
            score = float(np.max(row[4:]))
            if score < conf_thresh:
                continue
            cx, cy, bw, bh = row[:4]
            x1 = (cx - bw / 2.0 - dw) / ratio
            y1 = (cy - bh / 2.0 - dh) / ratio
            x2 = (cx + bw / 2.0 - dw) / ratio
            y2 = (cy + bh / 2.0 - dh) / ratio

            bx1 = max(0, min(w - 1, int(round(x1))))
            by1 = max(0, min(h - 1, int(round(y1))))
            bx2 = max(0, min(w, int(round(x2))))
            by2 = max(0, min(h, int(round(y2))))
            if bx2 <= bx1 or by2 <= by1:
                continue
            boxes_xywh.append([bx1, by1, bx2 - bx1, by2 - by1])
            scores.append(score)

        if not boxes_xywh:
            return []

        indices = cv2.dnn.NMSBoxes(boxes_xywh, scores, conf_thresh, iou_thresh)
        results = []
        if len(indices) > 0:
            for idx in np.array(indices).flatten():
                bx, by, bw, bh = boxes_xywh[idx]
                results.append((bx, by, bw, bh, float(scores[idx])))
        return results

    def _detect_pytorch(self, img, conf_thresh):
        res = self.pt_model.predict(img, conf=conf_thresh, imgsz=self.imgsz, verbose=False)[0]
        results = []
        for box in res.boxes:
            xyxy = box.xyxy[0].cpu().numpy()
            conf = float(box.conf[0].cpu().numpy())
            bx1, by1, bx2, by2 = int(xyxy[0]), int(xyxy[1]), int(xyxy[2]), int(xyxy[3])
            results.append((bx1, by1, max(1, bx2 - bx1), max(1, by2 - by1), conf))
        return results

    def _detect_fallback_bg(self, img):
        if self.bg_ref_gray is None:
            return []
        h, w = img.shape[:2]
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        ref = self.bg_ref_gray
        if ref.shape != gray.shape:
            ref = cv2.resize(ref, (w, h))

        diff = cv2.absdiff(gray, ref)
        sat = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[:, :, 1]

        road_mask = np.zeros((h, w), dtype=np.uint8)
        top_y = int(h * ROAD_TOP_Y_RATIO)
        road_mask[top_y : max(top_y + 1, h - 10), 15 : max(16, w - 15)] = 255
        diff = cv2.bitwise_and(diff, diff, mask=road_mask)

        is_car = (diff > 42) | ((diff > 25) & (sat > 45))
        thresh = np.zeros_like(diff, dtype=np.uint8)
        thresh[is_car & (road_mask > 0)] = 255

        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
        thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel, iterations=1)
        thresh = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel, iterations=1)
        cnts, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        results = []
        for c in cnts:
            if cv2.contourArea(c) <= 2000:
                continue
            bx, by, bw, bh = cv2.boundingRect(c)
            aspect = bh / float(max(1, bw))
            if aspect > 2.8 or aspect < 0.4 or by < int(h * 0.26):
                continue
            results.append((bx, by, bw, bh, 0.75))
        return results

    def detect(self, img, conf_thresh=0.35, lane1_max_pct=LANE_1_MAX_PCT, lane2_max_pct=LANE_2_MAX_PCT):
        """Phát hiện xe và gán nhãn làn đường theo ranh giới động."""
        h, w = img.shape[:2]
        raw_boxes = []
        if self.backend == "onnx":
            raw_boxes = self._detect_onnx(img, conf_thresh)
        elif self.backend == "pytorch":
            raw_boxes = self._detect_pytorch(img, conf_thresh)
        elif self.backend == "fallback_bg":
            raw_boxes = self._detect_fallback_bg(img)

        vehicles = []
        for bx, by, bw, bh, conf in raw_boxes:
            cx = bx + bw / 2.0
            cy = by + bh / 2.0
            lane_id, lane_name, pct = get_lane_id(
                cx, w, lane1_max_pct=lane1_max_pct, lane2_max_pct=lane2_max_pct
            )
            vehicles.append(
                {
                    "bbox": (bx, by, bw, bh),
                    "center": (cx, cy),
                    "conf": conf,
                    "lane_id": lane_id,
                    "lane_name": lane_name,
                    "pct": pct,
                }
            )
        return vehicles


_DEFAULT_DETECTOR = None


def get_default_detector():
    global _DEFAULT_DETECTOR
    if _DEFAULT_DETECTOR is None:
        _DEFAULT_DETECTOR = VehicleDetector()
    return _DEFAULT_DETECTOR


def detect_vehicles(
    img,
    conf_thresh=0.35,
    lane1_max_pct=LANE_1_MAX_PCT,
    lane2_max_pct=LANE_2_MAX_PCT,
    detector=None,
):
    """Hàm tương thích ngược để phát hiện xe trên 1 frame ảnh."""
    det = detector or get_default_detector()
    return det.detect(
        img,
        conf_thresh=conf_thresh,
        lane1_max_pct=lane1_max_pct,
        lane2_max_pct=lane2_max_pct,
    )


def draw_hud_and_fusion(
    img,
    vehicles,
    violation_lane,
    violation_db=88.5,
    lane1_max_pct=LANE_1_MAX_PCT,
    lane2_max_pct=LANE_2_MAX_PCT,
    corr=None,
):
    """Vẽ lớp phủ HUD phân tích vi phạm và cắt ảnh vùng xe vi phạm."""
    out = img.copy()
    h, w = out.shape[:2]
    road_top_y = int(h * ROAD_TOP_Y_RATIO)

    x1 = int(w * (lane1_max_pct / 100.0))
    x2 = int(w * (lane2_max_pct / 100.0))

    # 1. Vẽ 2 vạch phân làn
    for vx in (x1, x2):
        for y in range(road_top_y, h, 20):
            cv2.line(out, (vx, y), (vx, min(y + 12, h)), (255, 240, 0), 2)

    # 2. Nhãn 3 làn đường
    lane_headers = [
        ("LAN 1 (TRAI)", x1 // 2, (0, 255, 136)),
        ("LAN 2 (GIUA)", x1 + (x2 - x1) // 2, (3, 183, 255)),
        ("LAN 3 (PHAI)", x2 + (w - x2) // 2, (255, 240, 0)),
    ]
    for name, cx, col in lane_headers:
        cv2.rectangle(out, (cx - 55, road_top_y - 26), (cx + 55, road_top_y - 4), (20, 15, 7), -1)
        cv2.rectangle(out, (cx - 55, road_top_y - 26), (cx + 55, road_top_y - 4), col, 1)
        cv2.putText(out, name, (cx - 48, road_top_y - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.42, col, 1, cv2.LINE_AA)

    # 3. So khớp xe với làn vi phạm TDoA (Fusion Decision)
    has_match = False
    violator_crop = None
    matched_vehicles = []

    for v in vehicles:
        x, y, bw, bh = v["bbox"]
        lane_id = v["lane_id"]
        conf = v.get("conf", 1.0)

        if lane_id == violation_lane:
            has_match = True
            matched_vehicles.append(v)
            box_col = (0, 0, 255)
            label = f"[VI PHAM] L{lane_id} ({conf*100:.0f}%) | {violation_db:.1f}dB"

            rx = 0 if lane_id == 1 else (x1 if lane_id == 2 else x2)
            rw = x1 if lane_id == 1 else ((x2 - x1) if lane_id == 2 else (w - x2))
            overlay = out.copy()
            cv2.rectangle(overlay, (rx, road_top_y), (rx + rw, h), (0, 0, 255), -1)
            cv2.addWeighted(overlay, 0.20, out, 0.80, 0, out)

            cv2.rectangle(out, (x, y), (x + bw, y + bh), box_col, 3)
            cv2.rectangle(out, (x, max(0, y - 24)), (x + bw, y), box_col, -1)
            cv2.putText(out, label, (x + 4, max(14, y - 7)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA)

            if violator_crop is None:
                cy1, cy2 = max(0, y), min(h, y + bh)
                cx1, cx2 = max(0, x), min(w, x + bw)
                violator_crop = img[cy1:cy2, cx1:cx2]
        else:
            box_col = (0, 255, 136)
            label = f"[HOP LE] L{lane_id} ({conf*100:.0f}%)"
            cv2.rectangle(out, (x, y), (x + bw, y + bh), box_col, 2)
            cv2.rectangle(out, (x, max(0, y - 20)), (x + bw, y), (20, 15, 7), -1)
            cv2.rectangle(out, (x, max(0, y - 20)), (x + bw, y), box_col, 1)
            cv2.putText(out, label, (x + 4, max(12, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.40, box_col, 1, cv2.LINE_AA)

    # 4. Banner HUD Header
    banner_h = 56
    cv2.rectangle(out, (0, 0), (w, banner_h), (15, 10, 7), -1)
    cv2.line(out, (0, banner_h), (w, banner_h), (0, 240, 255), 2)

    corr_txt = f" | corr={corr:.2f}" if corr is not None else ""
    status_str = f"TDoA LAN VI PHAM: LAN {violation_lane} ({violation_db:.1f} dB{corr_txt})"
    if has_match:
        res_str = f">> KET QUA: [KHOP] - XE LAN {violation_lane} VI PHAM TIENG ON!"
        res_col = (0, 60, 255)
    else:
        res_str = f">> KET QUA: [KHONG KHOP] - KHONG CO XE LAN {violation_lane} (NHIEU)"
        res_col = (0, 215, 255)

    cv2.putText(out, status_str, (12, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (255, 255, 255), 1, cv2.LINE_AA)
    cv2.putText(out, res_str, (12, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.48, res_col, 2, cv2.LINE_AA)

    return out, has_match, violator_crop


def run_fusion(
    img,
    violation_lane,
    violation_db=88.5,
    lane1_max_pct=LANE_1_MAX_PCT,
    lane2_max_pct=LANE_2_MAX_PCT,
    conf_thresh=0.35,
    corr=None,
    rotate_270=False,
    detector=None,
):
    """Pipeline Fusion hoàn chỉnh cho Edge Server: (tùy chọn xoay 270°) -> detect -> đối chiếu làn."""
    proc_img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE) if rotate_270 else img
    det = detector or get_default_detector()

    t0 = time.perf_counter()
    vehicles = det.detect(
        proc_img,
        conf_thresh=conf_thresh,
        lane1_max_pct=lane1_max_pct,
        lane2_max_pct=lane2_max_pct,
    )
    inference_ms = (time.perf_counter() - t0) * 1000.0

    annotated_img, has_match, violator_crop = draw_hud_and_fusion(
        proc_img,
        vehicles,
        violation_lane=violation_lane,
        violation_db=violation_db,
        lane1_max_pct=lane1_max_pct,
        lane2_max_pct=lane2_max_pct,
        corr=corr,
    )
    matched_vehicles = [v for v in vehicles if v["lane_id"] == violation_lane]

    return {
        "annotated_img": annotated_img,
        "has_match": has_match,
        "violator_crop": violator_crop,
        "vehicles": vehicles,
        "matched_vehicles": matched_vehicles,
        "inference_ms": round(inference_ms, 2),
        "backend": det.backend,
    }


def test_inference_on_dataset():
    out_dir = "output"
    os.makedirs(out_dir, exist_ok=True)

    sample_tests = [
        ("dataset/images/empty_004_20261116_123407.jpg", 2, 85.0, "Đường trống (TDoA báo Làn 2 -> Kỳ vọng: Không khớp)"),
        ("dataset/images/lane1_031_20261116_123749.jpg", 1, 91.2, "Xe Làn 1 (TDoA báo Làn 1 -> Kỳ vọng: Khớp xe làn 1)"),
        ("dataset/images/lane2_018_20261116_123503.jpg", 2, 94.5, "Xe Làn 2 (TDoA báo Làn 2 -> Kỳ vọng: Khớp xe làn 2)"),
        ("dataset/images/lane3_050_20261116_124008.jpg", 3, 89.8, "Xe Làn 3 (TDoA báo Làn 3 -> Kỳ vọng: Khớp xe làn 3)"),
        ("dataset/images/multi_058_20261116_124050.jpg", 2, 96.0, "Nhiều xe (TDoA báo Làn 2 -> Kỳ vọng: Chỉ phạt xe làn 2)"),
    ]

    print("\n" + "=" * 60)
    print("  CHẠY ĐÁNH GIÁ ACOUSTIC-VISION FUSION VỚI DỮ LIỆU THỰC TẾ")
    print("=" * 60)

    for idx, (img_path, lane, db, desc) in enumerate(sample_tests):
        if not os.path.exists(img_path):
            continue
        img = cv2.imread(img_path)
        base = os.path.basename(img_path)
        result = run_fusion(img, violation_lane=lane, violation_db=db)

        res_name = f"eval_{idx+1}_{base}"
        cv2.imwrite(os.path.join(out_dir, res_name), result["annotated_img"])
        if result["violator_crop"] is not None and result["violator_crop"].size > 0:
            cv2.imwrite(os.path.join(out_dir, f"crop_plate_{idx+1}_{base}"), result["violator_crop"])

        eval_str = "[KHỚP]" if result["has_match"] else "[KHÔNG KHỚP]"
        print(f"\n[Mẫu {idx+1}] {base} (backend={result['backend']}, {result['inference_ms']:.1f} ms)")
        print(f"  • Kịch bản: {desc}")
        print(f"  • Phát hiện: {len(result['vehicles'])} xe")
        for v in result["vehicles"]:
            print(f"      - {v['lane_name']}: BBox={v['bbox']}, Conf={v['conf']*100:.1f}%, X_pct={v['pct']:.1f}%")
        print(f"  • Quyết định Fusion: {eval_str}")


if __name__ == "__main__":
    test_inference_on_dataset()

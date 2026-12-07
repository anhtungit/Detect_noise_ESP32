"""
train_yolo.py: Pipeline huấn luyện YOLOv8n với Stratified Train/Val Split,
Data Augmentation, xuất mô hình ONNX và benchmark tốc độ suy luận.
"""

import argparse
from collections import defaultdict
import glob
import os
import random
import shutil
import time


def setup_train_val_split(dataset_root="dataset", val_ratio=0.2, seed=42):
    """Chia tập train/val theo nhóm (stratified) dựa trên tiền tố tên file."""
    src_img_dir = os.path.join(dataset_root, "images")
    src_lbl_dir = os.path.join(dataset_root, "labels")

    train_img_dir = os.path.join(dataset_root, "train", "images")
    train_lbl_dir = os.path.join(dataset_root, "train", "labels")
    val_img_dir = os.path.join(dataset_root, "val", "images")
    val_lbl_dir = os.path.join(dataset_root, "val", "labels")

    for d in (train_img_dir, train_lbl_dir, val_img_dir, val_lbl_dir):
        os.makedirs(d, exist_ok=True)
        for old_file in glob.glob(os.path.join(d, "*")):
            if os.path.isfile(old_file):
                os.remove(old_file)

    all_images = sorted(glob.glob(os.path.join(src_img_dir, "*.jpg")))
    if not all_images:
        raise FileNotFoundError(f"Không tìm thấy ảnh *.jpg trong {src_img_dir}")

    groups = defaultdict(list)
    for img_path in all_images:
        prefix = os.path.basename(img_path).split("_")[0]
        groups[prefix].append(img_path)

    rng = random.Random(seed)
    val_set = set()
    summary_parts = []
    for prefix in sorted(groups.keys()):
        items = list(groups[prefix])
        rng.shuffle(items)
        n_val = max(1, round(len(items) * val_ratio))
        if n_val >= len(items) and len(items) > 1:
            n_val = len(items) - 1
        val_set.update(items[:n_val])
        summary_parts.append(f"{prefix}: {len(items) - n_val}/{n_val}")

    for img_path in all_images:
        base_name = os.path.splitext(os.path.basename(img_path))[0]
        lbl_path = os.path.join(src_lbl_dir, f"{base_name}.txt")
        is_val = img_path in val_set
        dst_img = val_img_dir if is_val else train_img_dir
        dst_lbl = val_lbl_dir if is_val else train_lbl_dir
        shutil.copy2(img_path, dst_img)
        if os.path.exists(lbl_path):
            shutil.copy2(lbl_path, dst_lbl)

    yaml_path = os.path.join(dataset_root, "data.yaml")
    yaml_content = (
        "path: .\n"
        "train: train/images\n"
        "val: val/images\n\n"
        "names:\n"
        "  0: vehicle\n"
    )
    with open(yaml_path, "w", encoding="utf-8") as yf:
        yf.write(yaml_content)

    train_count = len(all_images) - len(val_set)
    print(f"[Split] Tổng {len(all_images)} ảnh -> Train: {train_count}, Val: {len(val_set)}")
    print("[Split] Phân bổ train/val theo nhóm:", ", ".join(summary_parts))
    print(f"[Split] Đã ghi cấu hình tương đối: {yaml_path}")
    return yaml_path


def start_training(yaml_path, epochs=30, imgsz=320, batch=8, device="cpu"):
    """Huấn luyện YOLOv8n với augmentation ánh sáng/bóng đổ và lưu best.pt."""
    from ultralytics import YOLO

    print("\n" + "=" * 60)
    print("  HUẤN LUYỆN YOLOV8 NANO (STRATIFIED + AUGMENTATION)")
    print("=" * 60)

    model = YOLO("yolov8n.pt")
    model.train(
        data=yaml_path,
        epochs=epochs,
        imgsz=imgsz,
        batch=batch,
        workers=0,
        device=device,
        hsv_h=0.015,
        hsv_s=0.5,
        hsv_v=0.4,
        translate=0.05,
        scale=0.3,
        project="runs/detect",
        name="road_vehicle_model",
        exist_ok=True,
        verbose=True,
    )

    best_src = os.path.join("runs", "detect", "road_vehicle_model", "weights", "best.pt")
    os.makedirs("models", exist_ok=True)
    best_dst = os.path.join("models", "best.pt")
    if os.path.exists(best_src):
        shutil.copy2(best_src, best_dst)
        print(f"[Train] Đã cập nhật {best_dst}")
    return best_dst


def export_to_onnx(pt_path="models/best.pt", imgsz=320):
    """Xuất mô hình PyTorch sang ONNX (opset=12, simplify=True) tại models/best.onnx."""
    from ultralytics import YOLO

    if not os.path.exists(pt_path):
        raise FileNotFoundError(f"Không tìm thấy trọng số: {pt_path}")

    model = YOLO(pt_path)
    exported_path = model.export(format="onnx", imgsz=imgsz, opset=12, simplify=True)
    onnx_dst = os.path.join("models", "best.onnx")
    if exported_path and os.path.abspath(exported_path) != os.path.abspath(onnx_dst):
        shutil.copy2(exported_path, onnx_dst)
    print(f"[Export] Đã xuất mô hình ONNX: {onnx_dst}")
    return onnx_dst


def benchmark_models(val_dir="dataset/val/images", imgsz=320, pt_path="models/best.pt", onnx_path="models/best.onnx"):
    """So sánh tốc độ suy luận trung bình (ms/ảnh) giữa best.pt và best.onnx."""
    import cv2

    val_images = sorted(glob.glob(os.path.join(val_dir, "*.jpg")))
    if not val_images:
        print(f"[Benchmark] Không có ảnh trong {val_dir}")
        return

    imgs = [cv2.imread(p) for p in val_images]
    imgs = [im for im in imgs if im is not None]
    if not imgs:
        return

    print(f"\n[Benchmark] Đánh giá trên {len(imgs)} ảnh validation (imgsz={imgsz}):")

    if os.path.exists(pt_path):
        from ultralytics import YOLO

        pt_model = YOLO(pt_path)
        pt_model.predict(imgs[0], imgsz=imgsz, verbose=False)  # warm-up
        t0 = time.perf_counter()
        for im in imgs:
            pt_model.predict(im, imgsz=imgsz, verbose=False)
        pt_ms = (time.perf_counter() - t0) * 1000.0 / len(imgs)
        print(f"  • PyTorch ({pt_path}): {pt_ms:.2f} ms/ảnh")

    if os.path.exists(onnx_path):
        from detect_violator import VehicleDetector

        det = VehicleDetector(onnx_path=onnx_path, pt_path=pt_path)
        det.detect(imgs[0])  # warm-up
        t0 = time.perf_counter()
        for im in imgs:
            det.detect(im)
        onnx_ms = (time.perf_counter() - t0) * 1000.0 / len(imgs)
        print(f"  • ONNX ({onnx_path}, backend={det.backend}): {onnx_ms:.2f} ms/ảnh")


def parse_args():
    parser = argparse.ArgumentParser(description="Huấn luyện và xuất ONNX cho mô hình nhận diện xe")
    parser.add_argument("--epochs", type=int, default=30, help="Số epoch huấn luyện (mặc định: 30)")
    parser.add_argument("--imgsz", type=int, default=320, help="Kích thước ảnh đầu vào (mặc định: 320)")
    parser.add_argument("--batch", type=int, default=8, help="Batch size (mặc định: 8)")
    parser.add_argument("--device", type=str, default="cpu", help="Thiết bị huấn luyện (cpu/0)")
    parser.add_argument("--val-ratio", type=float, default=0.2, help="Tỉ lệ validation theo từng nhóm")
    parser.add_argument("--split-only", action="store_true", help="Chỉ chia tập train/val rồi thoát")
    parser.add_argument("--export-only", action="store_true", help="Chỉ xuất ONNX và benchmark từ models/best.pt")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.export_only:
        onnx_file = export_to_onnx("models/best.pt", imgsz=args.imgsz)
        benchmark_models(imgsz=args.imgsz, onnx_path=onnx_file)
    else:
        yaml_path = setup_train_val_split(val_ratio=args.val_ratio)
        if not args.split_only:
            pt_file = start_training(
                yaml_path,
                epochs=args.epochs,
                imgsz=args.imgsz,
                batch=args.batch,
                device=args.device,
            )
            onnx_file = export_to_onnx(pt_file, imgsz=args.imgsz)
            benchmark_models(imgsz=args.imgsz, pt_path=pt_file, onnx_path=onnx_file)

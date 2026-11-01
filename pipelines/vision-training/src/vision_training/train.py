"""6·7단계: 라벨 스냅샷으로 YOLO를 fine-tune하고 test로 평가한다.

1. snapshots/<snapshot>/labels로 YOLO 데이터 폴더(datasets/<snapshot>/images|labels/<split>/)를 만든다.
   이미지는 frames/를 가리키는 링크이고 검수(Submit)된 이미지만 들어간다.
2. 사전학습 모델(--model)을 artifact 한 클래스로 학습한다. 설정은 s2_data.yaml의 train을 따른다.
3. best.pt로 test를 평가한다.
   - mAP50, mAP50-95: ultralytics 기본 검출 지표
   - 중앙 타깃 적중률: 정답 박스가 있는 이미지에서, 화면 중앙에 가장 가까운 예측 박스(conf 이상)가
     화면 중앙에 가장 가까운 정답 박스와 IoU center_iou 이상 겹치는 비율 (S3가 고르는 방식)
   - 빈 장면 오탐률: 정답이 빈 라벨인 이미지에서 conf 이상 박스를 하나라도 낸 비율
4. runs/summary.csv에 한 줄을 더해 스냅샷·모델별로 비교한다.

실행 (GPU 서버, 가중치를 받을 폴더에서):
    cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.train \\
        --out ~/data/s2 --snapshot v1 --model yolo26n.pt
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import yaml

from vision_training.split import DEFAULT_CONFIG

SPLITS = ("train", "val", "test")
SUMMARY_FIELDS = ["run", "snapshot", "model", "train_images", "train_boxes", "epochs_run", "map50", "map50_95",
                  "center_hit", "center_images", "negative_fp", "negative_images", "infer_ms", "conf"]


def read_boxes(path: Path) -> list[tuple[float, float, float, float]]:
    """YOLO 라벨 → (cx, cy, w, h) 목록(0~1)."""
    return [tuple(map(float, line.split()[1:5])) for line in path.read_text().splitlines() if line.strip()]


def iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx1, by1, bx2, by2 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    inter = max(0.0, min(ax2, bx2) - max(ax1, bx1)) * max(0.0, min(ay2, by2) - max(ay1, by1))
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def center_box(boxes):
    """화면 중앙(0.5, 0.5)에 박스 중심이 가장 가까운 박스. 없으면 None."""
    return min(boxes, key=lambda b: (b[0] - 0.5) ** 2 + (b[1] - 0.5) ** 2, default=None)


def score_images(pairs, center_iou: float) -> dict:
    """pairs: (정답 박스들, conf 기준을 넘은 예측 박스들). 중앙 타깃 적중률과 빈 장면 오탐률을 센다."""
    hits = center_total = fp = negatives = 0
    for truth, pred in pairs:
        if truth:
            center_total += 1
            chosen = center_box(pred)
            hits += chosen is not None and iou(chosen, center_box(truth)) >= center_iou
        else:
            negatives += 1
            fp += bool(pred)
    return {
        "center_hit": round(hits / center_total, 4) if center_total else None,
        "center_images": center_total,
        "negative_fp": round(fp / negatives, 4) if negatives else None,
        "negative_images": negatives,
    }


def build_dataset(out: Path, snapshot: str) -> tuple[Path, dict]:
    """스냅샷 라벨로 ultralytics 형식 폴더를 만든다(이미지는 링크). data.yaml 경로와 세트별 수를 돌려준다."""
    labels_root = out / "snapshots" / snapshot / "labels"
    if not labels_root.is_dir():
        raise SystemExit(f"스냅샷이 없습니다: {labels_root}")
    root = out / "datasets" / snapshot
    counts = {}
    for split in SPLITS:
        images, boxes = 0, 0
        for label in sorted((labels_root / split).rglob("*.txt")):
            group = label.parent.name
            name = f"{group}__{label.stem}"
            image_link = root / "images" / split / f"{name}.jpg"
            image_link.parent.mkdir(parents=True, exist_ok=True)
            if not image_link.exists():
                image_link.symlink_to(out / "frames" / split / group / f"{label.stem}.jpg")
            label_copy = root / "labels" / split / f"{name}.txt"
            label_copy.parent.mkdir(parents=True, exist_ok=True)
            label_copy.write_text(label.read_text())
            images += 1
            boxes += len(read_boxes(label))
        counts[split] = {"images": images, "boxes": boxes}
    data_yaml = root / "data.yaml"
    data_yaml.write_text(yaml.safe_dump({"path": str(root), "train": "images/train", "val": "images/val",
                                         "test": "images/test", "names": {0: "artifact"}}, allow_unicode=True))
    return data_yaml, counts


def evaluate_test(model, data_yaml: Path, config: dict, device: str, save_dir: Path, batch: int) -> dict:
    """test 세트로 mAP·중앙 타깃 적중률·빈 장면 오탐률·추론 시간을 잰다. model은 .pt·.onnx(batch 1) 모두 된다."""
    metrics = model.val(data=str(data_yaml), split="test", imgsz=config["imgsz"], batch=batch, iou=config["nms_iou"],
                        device=device, project=str(save_dir), name="test", plots=True, verbose=False)
    test_images = sorted((data_yaml.parent / "images" / "test").glob("*.jpg"))
    pairs, infer_ms = [], []
    for start in range(0, len(test_images), batch):
        chunk = test_images[start:start + batch]
        for path, result in zip(chunk, model.predict([str(p) for p in chunk], imgsz=config["imgsz"],
                                                     conf=config["conf"], iou=config["nms_iou"], device=device,
                                                     verbose=False)):
            truth = read_boxes(data_yaml.parent / "labels" / "test" / f"{path.stem}.txt")
            pairs.append((truth, [tuple(b) for b in result.boxes.xywhn.tolist()]))
            infer_ms.append(result.speed["inference"])
    return {
        "map50": round(float(metrics.box.map50), 4), "map50_95": round(float(metrics.box.map), 4),
        **score_images(pairs, config["center_iou"]),
        "infer_ms": round(sum(infer_ms) / len(infer_ms), 2), "conf": config["conf"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="snapshots/·frames/가 있는 폴더")
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--model", default="yolo26n.pt", help="사전학습 가중치 (예: yolo26n.pt, yolo26s.pt)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--device", default="0")
    args = parser.parse_args()

    from ultralytics import YOLO  # 학습 그룹(train)에만 있으므로 실행할 때 불러온다.

    config = yaml.safe_load(args.config.read_text())["train"]
    out = args.out.expanduser()
    data_yaml, counts = build_dataset(out, args.snapshot)
    print("데이터:", counts)
    if not counts["val"]["images"] or not counts["test"]["images"]:
        raise SystemExit("val·test 라벨이 없습니다.")

    run_name = f"{args.snapshot}_{Path(args.model).stem}"
    runs = out / "runs"
    model = YOLO(args.model)
    model.train(data=str(data_yaml), imgsz=config["imgsz"], epochs=config["epochs"], patience=config["patience"],
                batch=config["batch"], seed=config["seed"], deterministic=True, device=args.device,
                project=str(runs), name=run_name, exist_ok=False, plots=True, verbose=False)
    run_dir = Path(model.trainer.save_dir)
    best = YOLO(run_dir / "weights" / "best.pt")

    row = {
        "run": run_dir.name, "snapshot": args.snapshot, "model": Path(args.model).stem,
        "train_images": counts["train"]["images"], "train_boxes": counts["train"]["boxes"],
        "epochs_run": model.trainer.epoch + 1,
        **evaluate_test(best, data_yaml, config, args.device, run_dir, config["batch"]),
    }
    (run_dir / "result.json").write_text(json.dumps({**row, "counts": counts, "train_config": config},
                                                    ensure_ascii=False, indent=2))
    summary = runs / "summary.csv"
    new = not summary.exists()
    with summary.open("a", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=SUMMARY_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)
    print(json.dumps(row, ensure_ascii=False, indent=2))
    print(f"→ {run_dir}, {summary}")


if __name__ == "__main__":
    main()

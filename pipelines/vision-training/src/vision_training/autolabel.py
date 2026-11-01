"""4단계: YOLO-World로 라벨 초안 만들기(labels_auto/, ls_tasks.json).

frames.csv에서 남긴 프레임마다 문구(prompts)로 박스를 찾고, 문구와 관계없이 모두 artifact(클래스 0)로 합친다.
- labels_auto/<split>/<group>/<stem>.txt: YOLO 형식 초안(class cx cy w h, 0~1). 박스가 없으면 빈 파일.
- ls_tasks.json: Label Studio 가져오기용. 초안을 predictions로 넣어 검수자가 고치기만 하면 되게 한다.
초안은 검수 전 자료이며 학습에 바로 쓰지 않는다.

실행 (GPU 서버, 가중치를 받을 폴더에서):
    cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.autolabel --out ~/data/s2
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

import yaml

from vision_training.split import DEFAULT_CONFIG

LS_IMAGE_PREFIX = "/data/local-files/?d="


def filter_boxes(boxes: list[tuple[float, float, float, float, float, int]], width: int, height: int,
                 min_short_side: float, max_area_ratio: float) -> list[tuple[float, float, float, float, float, int]]:
    """(x1, y1, x2, y2, conf, prompt_index) 중 라벨 기준에 맞는 것만 남긴다."""
    kept = []
    for x1, y1, x2, y2, conf, prompt in boxes:
        w, h = x2 - x1, y2 - y1
        if min(w, h) < min_short_side or w * h > max_area_ratio * width * height:
            continue
        kept.append((x1, y1, x2, y2, conf, prompt))
    return kept


def yolo_line(box, width: int, height: int) -> str:
    x1, y1, x2, y2 = box[:4]
    return f"0 {(x1 + x2) / 2 / width:.6f} {(y1 + y2) / 2 / height:.6f} {(x2 - x1) / width:.6f} {(y2 - y1) / height:.6f}"


def ls_task(row: dict, boxes, width: int, height: int, model_version: str, prompts: list[str]) -> dict:
    result = [
        {
            "id": f"b{i}",
            "from_name": "label",
            "to_name": "image",
            "type": "rectanglelabels",
            "original_width": width,
            "original_height": height,
            "score": round(conf, 3),
            "value": {
                "x": x1 / width * 100, "y": y1 / height * 100,
                "width": (x2 - x1) / width * 100, "height": (y2 - y1) / height * 100,
                "rotation": 0, "rectanglelabels": ["artifact"],
            },
            "meta": {"text": [prompts[prompt]]},
        }
        for i, (x1, y1, x2, y2, conf, prompt) in enumerate(boxes)
    ]
    return {
        "data": {"image": LS_IMAGE_PREFIX + "frames/" + row["file"], "file": row["file"],
                 "split": row["split"], "group": row["group"]},
        "predictions": [{"model_version": model_version, "result": result,
                         "score": round(max((b[4] for b in boxes), default=0.0), 3)}],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="frames.csv가 있는 폴더")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()

    from ultralytics import YOLOWorld  # 학습 그룹(train)에만 있으므로 실행할 때 불러온다.

    config = yaml.safe_load(args.config.read_text())["autolabel"]
    out = args.out.expanduser()
    with (out / "frames.csv").open() as file:
        rows = [row for row in csv.DictReader(file) if row["status"] == "keep"]

    model = YOLOWorld(config["model"])
    model.set_classes(config["prompts"])
    sources = [str(out / "frames" / row["file"]) for row in rows]

    def predict_all():
        # 경로 목록을 한 번에 넘기면 전부 한 배치로 GPU에 올라가므로 나눠 넣는다.
        for start in range(0, len(sources), config["batch"]):
            yield from model.predict(sources[start:start + config["batch"]], imgsz=config["imgsz"],
                                     conf=config["conf"], iou=config["iou"], agnostic_nms=True, verbose=False)

    tasks, per_split, per_prompt, box_counts = [], Counter(), Counter(), Counter()
    for row, result in zip(rows, predict_all()):
        height, width = result.orig_shape
        raw = [(*xyxy, conf, int(cls)) for xyxy, conf, cls in
               zip(result.boxes.xyxy.tolist(), result.boxes.conf.tolist(), result.boxes.cls.tolist())]
        boxes = filter_boxes(raw, width, height, config["min_short_side"], config["max_area_ratio"])
        label_path = out / "labels_auto" / Path(row["file"]).with_suffix(".txt")
        label_path.parent.mkdir(parents=True, exist_ok=True)
        label_path.write_text("".join(yolo_line(b, width, height) + "\n" for b in boxes))
        tasks.append(ls_task(row, boxes, width, height, Path(config["model"]).stem, config["prompts"]))
        per_split[(row["split"], "empty" if not boxes else "boxed")] += 1
        per_prompt.update(config["prompts"][b[5]] for b in boxes)
        box_counts[min(len(boxes), 5)] += 1

    (out / "ls_tasks.json").write_text(json.dumps(tasks, ensure_ascii=False))
    for split in ("train", "val", "test"):
        print(f"{split:5s} 박스 있음={per_split[(split, 'boxed')]:5d} 없음={per_split[(split, 'empty')]:4d}")
    print("프레임당 박스 수(5=5개 이상):", dict(sorted(box_counts.items())))
    print("문구별 박스 수:", dict(per_prompt.most_common()))
    print(f"→ {out / 'labels_auto'}, {out / 'ls_tasks.json'} ({len(tasks)}장)")


if __name__ == "__main__":
    main()

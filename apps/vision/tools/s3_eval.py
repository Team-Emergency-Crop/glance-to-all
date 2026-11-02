"""S3 타깃 선택 평가 (개발 전용): 라벨이 있는 프레임에 S2 검출 → S3 선택을 돌려 기준값을 비교한다.

정답 타깃은 S2 평가와 같이 '화면 중앙에 가장 가까운 정답 박스'로 둔다. 정답 박스 중심이 화면 중앙에서 먼 프레임
(걸어가며 찍힌 프레임 등)은 사용자가 겨눈 장면이 아니므로 따로 센다.
검출 결과는 --cache JSON에 저장해 두고 기준값만 바꿔 빠르게 다시 계산한다. 프레임·라벨은 Git 밖(학습 서버 datasets/)에 있다.

실행 (저장소 루트):
    uv run --directory apps/vision --locked python tools/s3_eval.py --images <images/val> --labels <labels/val> \\
        --cache <val_det.json> --grid
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
from pathlib import Path

import cv2

from glance_vision.detection import ArtifactDetector, Detection, closest_to_center, load_detection_config
from glance_vision.targeting import TargetingConfig, load_targeting_config, select_target

APP_ROOT = Path(__file__).resolve().parents[1]
GRID = {
    "center_sigma": [0.08, 0.1, 0.12, 0.15, 0.2, 0.25],
    "size_full": [0.005, 0.01, 0.02, 0.04],
    "min_score": [0.0, 0.05, 0.1, 0.15, 0.2, 0.3],
}


def iou(a, b) -> float:
    inter = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def load_frames(images: Path, labels: Path, cache: Path) -> list[dict]:
    """프레임별 크기·정답 박스(픽셀)·검출 결과. 검출은 cache에 없을 때만 돌린다."""
    cached = json.loads(cache.read_text()) if cache.exists() else {}
    detector = None
    frames = []
    for path in sorted(images.glob("*.jpg")):
        if path.name not in cached:
            detector = detector or ArtifactDetector(load_detection_config(APP_ROOT / "config" / "s2_detection.yaml"))
            image = cv2.imread(str(path))
            cached[path.name] = {"size": [image.shape[1], image.shape[0]],
                                 "detections": [d.as_dict() for d in detector.detect(image)]}
        entry = cached[path.name]
        width, height = entry["size"]
        truth = []
        for line in (labels / f"{path.stem}.txt").read_text().splitlines():
            if line.strip():
                cx, cy, w, h = map(float, line.split()[1:5])
                truth.append(((cx - w / 2) * width, (cy - h / 2) * height, (cx + w / 2) * width, (cy + h / 2) * height))
        frames.append({"name": path.name, "group": path.name.split("__")[0], "width": width, "height": height,
                       "truth": truth,
                       "detections": [Detection(*d["box"], d["conf"]) for d in entry["detections"]]})
    cache.write_text(json.dumps(cached))
    return frames


def center_distance(box, width, height) -> float:
    return math.hypot((box[0] + box[2]) / 2 / width - 0.5, (box[1] + box[3]) / 2 / height - 0.5)


def evaluate(frames: list[dict], choose, centered_max: float) -> dict:
    """choose(frame) → 고른 박스(x1,y1,x2,y2) 또는 None. 정답 위치별 적중·놓침과 빈 장면 판정을 센다."""
    counts = {key: 0 for key in ("centered", "centered_hit", "centered_wrong", "centered_none",
                                 "off_center", "off_center_pick", "negative", "negative_none")}
    for frame in frames:
        picked = choose(frame)
        if not frame["truth"]:
            counts["negative"] += 1
            counts["negative_none"] += picked is None
            continue
        gt = min(frame["truth"], key=lambda box: center_distance(box, frame["width"], frame["height"]))
        if center_distance(gt, frame["width"], frame["height"]) > centered_max:
            counts["off_center"] += 1
            counts["off_center_pick"] += picked is not None
            continue
        counts["centered"] += 1
        if picked is None:
            counts["centered_none"] += 1
        elif iou(picked, gt) >= 0.5:
            counts["centered_hit"] += 1
        else:
            counts["centered_wrong"] += 1
    rate = lambda part, whole: round(counts[part] / counts[whole], 4) if counts[whole] else None
    return {**counts, "hit_rate": rate("centered_hit", "centered"), "wrong_rate": rate("centered_wrong", "centered"),
            "none_rate": rate("centered_none", "centered"), "negative_none_rate": rate("negative_none", "negative"),
            "off_center_pick_rate": rate("off_center_pick", "off_center")}


def targeting_choice(config: TargetingConfig):
    def choose(frame):
        result = select_target(frame["detections"], frame["width"], frame["height"], config)
        d = result.target.detection if result.target else None
        return None if d is None else (d.x1, d.y1, d.x2, d.y2)
    return choose


def nearest_choice(frame):
    """S2 임시 규칙: 거리 제한 없이 중앙에 가장 가까운 검출."""
    d = closest_to_center(frame["detections"], frame["width"], frame["height"])
    return None if d is None else (d.x1, d.y1, d.x2, d.y2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True, help="검출 결과 JSON (없으면 만든다)")
    parser.add_argument("--config", type=Path, default=APP_ROOT / "config" / "s3_targeting.yaml")
    parser.add_argument("--centered-max", type=float, default=0.2,
                        help="정답 박스 중심이 화면 중앙에서 이 거리 이내면 '겨눈 프레임'으로 본다")
    parser.add_argument("--grid", action="store_true", help="기준값 조합을 비교해 상위 10개를 보인다")
    parser.add_argument("--groups", action="store_true", help="그룹별 결과도 보인다")
    args = parser.parse_args()

    frames = load_frames(args.images, args.labels, args.cache)
    config = load_targeting_config(args.config)
    report = {"frames": len(frames), "centered_max": args.centered_max,
              "nearest (S2 임시 규칙)": evaluate(frames, nearest_choice, args.centered_max),
              "targeting (설정값)": {"config": vars(config), **evaluate(frames, targeting_choice(config), args.centered_max)}}
    if args.groups:
        report["groups"] = {group: evaluate([f for f in frames if f["group"] == group], targeting_choice(config),
                                            args.centered_max)
                            for group in sorted({f["group"] for f in frames})}
    if args.grid:
        rows = []
        for values in itertools.product(*GRID.values()):
            candidate = TargetingConfig(**dict(zip(GRID, values)), crop_margin=config.crop_margin)
            result = evaluate(frames, targeting_choice(candidate), args.centered_max)
            # 겨눈 프레임 적중과 빈 장면 '없음' 판정을 같은 무게로 본다.
            rows.append((result["hit_rate"] + result["negative_none_rate"], dict(zip(GRID, values)), result))
        rows.sort(key=lambda row: -row[0])
        report["grid_top10"] = [{"objective": round(o, 4), **params,
                                 **{k: r[k] for k in ("hit_rate", "wrong_rate", "none_rate", "negative_none_rate",
                                                      "off_center_pick_rate")}} for o, params, r in rows[:10]]
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

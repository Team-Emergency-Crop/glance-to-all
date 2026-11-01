"""S5 작품 검색 확인 (개발 전용): 라벨이 있는 프레임에서 S2 → S3 크롭 → S5 검색을 Mac 런타임으로 돌린다.

학습 서버 평가(pipelines/vision-training embed.py eval)와 같은 쿼리를 Mac의 OpenCV DNN으로 다시 계산해
ONNX 변환·전처리가 맞는지(정답률이 같은지)와 CPU 처리 시간을 확인한다.
- gt: 겨눈 정답 박스(중앙 0.2 이내) 크롭, det: S2 검출에서 S3 설정값으로 고른 타깃 크롭(정답과 IoU 0.5 이상일 때)
- art_NN은 1위 작품이 맞는지, trash(목록 밖 전시품)는 1위 유사도만 센다(S6 기준값 참고).

실행 (저장소 루트):
    uv run --directory apps/vision --locked python tools/s5_eval.py --images <images/test> --labels <labels/test> \\
        --cache <test_det.json>
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import cv2
import numpy as np

from glance_vision.detection import Detection
from glance_vision.embedding import ArtworkEmbedder, load_embedding_config
from glance_vision.targeting import crop_square, load_targeting_config, select_target, square_crop_box
from s3_eval import center_distance, iou, load_frames

APP_ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True, help="S2 검출 결과 JSON (없으면 만든다)")
    parser.add_argument("--targeting", type=Path, default=APP_ROOT / "config" / "s3_targeting.yaml")
    parser.add_argument("--embedding", type=Path, default=APP_ROOT / "config" / "s5_embedding.yaml")
    parser.add_argument("--centered-max", type=float, default=0.2)
    args = parser.parse_args()

    targeting = load_targeting_config(args.targeting)
    embedder = ArtworkEmbedder(load_embedding_config(args.embedding))
    known = set(embedder.artwork_keys)
    rows = {"gt": [], "det": []}
    det_status = {"hit": 0, "wrong": 0, "no_target": 0}
    elapsed = []
    for frame in load_frames(args.images, args.labels, args.cache):
        if not frame["truth"]:
            continue
        width, height = frame["width"], frame["height"]
        gt = min(frame["truth"], key=lambda box: center_distance(box, width, height))
        if center_distance(gt, width, height) > args.centered_max:
            continue
        image = cv2.imread(str(args.images / frame["name"]))
        boxes = {"gt": square_crop_box(Detection(*gt, 1.0), targeting.crop_margin)}
        result = select_target(frame["detections"], width, height, targeting)
        if result.target is None:
            det_status["no_target"] += 1
        else:
            d = result.target.detection
            hit = iou((d.x1, d.y1, d.x2, d.y2), gt) >= 0.5
            det_status["hit" if hit else "wrong"] += 1
            if hit:
                boxes["det"] = result.crop_box
        for kind, box in boxes.items():
            start = time.perf_counter()
            matches = embedder.search(crop_square(image, box, targeting.pad_value))
            elapsed.append((time.perf_counter() - start) * 1000)
            rows[kind].append({"group": frame["group"], "top": matches[0].artwork_key, "score": matches[0].score,
                               "margin": matches[0].score - matches[1].score})

    pct = lambda values, p: round(float(np.percentile(values, p)), 4) if values else None
    report = {"embedder": embedder.name, "det_status": det_status,
              "search_ms": {"p50": pct(elapsed, 50), "p95": pct(elapsed, 95)}}
    for kind, items in rows.items():
        art = [r for r in items if r["group"] in known]
        correct = [r for r in art if r["top"] == r["group"]]
        trash = [r["score"] for r in items if r["group"] not in known]
        report[kind] = {
            "art_queries": len(art), "top1": round(len(correct) / len(art), 4) if art else None,
            "errors": sorted({f"{r['group']}→{r['top']}" for r in art if r["top"] != r["group"]}),
            "correct_score": {"p5": pct([r["score"] for r in correct], 5), "p50": pct([r["score"] for r in correct], 50)},
            "correct_margin_p5": pct([r["margin"] for r in correct], 5),
            "trash_score": {"n": len(trash), "p50": pct(trash, 50), "p95": pct(trash, 95), "max": pct(trash, 100)},
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

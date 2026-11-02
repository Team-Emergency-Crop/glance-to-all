"""S6 기준값 정하기 (개발 전용, Offline B): 양성·음성 쿼리로 high·margin·low 조합을 비교한다.

- 양성: art_NN 겨눈 프레임(중앙 0.2 이내) 크롭. gt = 정답 박스, det = S2 검출 → S3 타깃(정답과 IoU 0.5 이상)
- 음성
  - trash: 목록 밖 전시품 프레임의 정답 박스 크롭(겨눔 여부 무관)과 S3 타깃 크롭. DB에 넣지 않은 그룹이다
  - 작품 하나 빼기(loao): 양성 gt 쿼리에서 정답 작품을 DB에서 뺀 것처럼 계산한다. 목록과 비슷하지만 없는 유물을 흉내 낸다
판정은 카탈로그 ID와 무관한 원래 규칙(1위 유사도·1·2위 차이)으로 센다.
선택 기준: 음성을 RECOGNIZED로 낸 비율과 양성을 다른 작품으로 RECOGNIZED한 비율이 모두 --max-false 이하인 조합 중
양성 RECOGNIZED(정답)가 가장 많은 것. 같으면 high가 큰 쪽.
low는 양성 det 1위 유사도의 1퍼센타일 아래로 둔다(양성이 UNKNOWN이 되는 일이 1% 이하).

실행 (저장소 루트, val로 정하고 test로 확인):
    uv run --directory apps/vision --locked python tools/s6_eval.py --images <images/val> --labels <labels/val> \\
        --cache <val_det.json> --vectors <val_s6.npz>
    uv run --directory apps/vision --locked python tools/s6_eval.py ... test ... --check
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np

from glance_vision.detection import Detection
from glance_vision.decision import load_decision_config
from glance_vision.embedding import ArtworkEmbedder, load_embedding_config
from glance_vision.targeting import crop_square, load_targeting_config, select_target, square_crop_box
from s3_eval import center_distance, iou, load_frames

APP_ROOT = Path(__file__).resolve().parents[1]
HIGHS = [round(0.6 + 0.02 * i, 2) for i in range(16)]
MARGINS = [round(0.02 * i, 2) for i in range(11)]


def build_queries(args, embedder: ArtworkEmbedder) -> dict[str, np.ndarray]:
    """쿼리 벡터와 그룹. --vectors 파일이 있으면 다시 계산하지 않는다."""
    if args.vectors and args.vectors.exists():
        data = np.load(args.vectors)
        return {k: data[k] for k in data.files}
    targeting = load_targeting_config(APP_ROOT / "config" / "s3_targeting.yaml")
    known = set(embedder.artwork_keys)
    out = {kind: ([], []) for kind in ("pos_gt", "pos_det", "trash")}
    frames = load_frames(args.images, args.labels, args.cache)
    for index, frame in enumerate(frames):
        if index % 100 == 0:
            print(f"쿼리 벡터 계산 {index}/{len(frames)}", file=sys.stderr, flush=True)
        if not frame["truth"]:
            continue
        width, height = frame["width"], frame["height"]
        image = cv2.imread(str(args.images / frame["name"]))
        group = frame["group"]
        result = select_target(frame["detections"], width, height, targeting)
        crop_of = lambda box: crop_square(image, square_crop_box(Detection(*box, 1.0), targeting.crop_margin),
                                          targeting.pad_value)
        if group not in known:
            for box in frame["truth"]:
                out["trash"][0].append(embedder.embed(crop_of(box)))
                out["trash"][1].append(group)
            if result.target is not None:
                out["trash"][0].append(embedder.embed(crop_square(image, result.crop_box, targeting.pad_value)))
                out["trash"][1].append(group)
            continue
        gt = min(frame["truth"], key=lambda box: center_distance(box, width, height))
        if center_distance(gt, width, height) > args.centered_max:
            continue
        out["pos_gt"][0].append(embedder.embed(crop_of(gt)))
        out["pos_gt"][1].append(group)
        if result.target is not None:
            d = result.target.detection
            if iou((d.x1, d.y1, d.x2, d.y2), gt) >= 0.5:
                out["pos_det"][0].append(embedder.embed(crop_square(image, result.crop_box, targeting.pad_value)))
                out["pos_det"][1].append(group)
    data = {}
    for kind, (vectors, groups) in out.items():
        data[f"{kind}_vec"] = np.array(vectors, np.float32).reshape(-1, embedder.gallery.shape[1])
        data[f"{kind}_grp"] = np.array(groups)
    if args.vectors:
        np.savez(args.vectors, **data)
    return data


def per_artwork(vectors: np.ndarray, embedder: ArtworkEmbedder) -> np.ndarray:
    """쿼리 × 작품 최고 유사도."""
    sims = vectors @ embedder.gallery.T
    return np.stack([sims[:, embedder.keys == key].max(axis=1) for key in embedder.artwork_keys], axis=1)


def top2(scores: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    order = np.argsort(-scores, axis=1)
    rows = np.arange(len(scores))
    return order[:, 0], scores[rows, order[:, 0]], scores[rows, order[:, 0]] - scores[rows, order[:, 1]]


def outcome_counts(top: np.ndarray, margin: np.ndarray, correct: np.ndarray | None, high: float, gap: float,
                   low: float) -> dict:
    recognized = (top >= high) & (margin >= gap)
    unknown = top < low
    counts = {"n": int(len(top)), "recognized": int(recognized.sum()), "uncertain": int((~recognized & ~unknown).sum()),
              "unknown": int((~recognized & unknown).sum())}
    if correct is not None:
        counts["recognized_correct"] = int((recognized & correct).sum())
        counts["recognized_wrong"] = int((recognized & ~correct).sum())
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True, help="S2 검출 결과 JSON (없으면 만든다)")
    parser.add_argument("--vectors", type=Path, help="쿼리 벡터 캐시 .npz (없으면 만든다)")
    parser.add_argument("--centered-max", type=float, default=0.2)
    parser.add_argument("--max-false", type=float, default=0.01, help="허용하는 잘못된 RECOGNIZED 비율")
    parser.add_argument("--check", action="store_true", help="그리드 없이 config/s6_decision.yaml 값만 평가한다(test용)")
    args = parser.parse_args()

    embedder = ArtworkEmbedder(load_embedding_config(APP_ROOT / "config" / "s5_embedding.yaml"))
    data = build_queries(args, embedder)
    keys = embedder.artwork_keys
    sets = {}
    for kind in ("pos_gt", "pos_det"):
        scores = per_artwork(data[f"{kind}_vec"], embedder)
        best, top, margin = top2(scores)
        truth = np.array([keys.index(g) for g in data[f"{kind}_grp"]])
        sets[kind] = (top, margin, best == truth)
        if kind == "pos_gt":
            loao = scores.copy()
            loao[np.arange(len(loao)), truth] = -1.0
            _, l_top, l_margin = top2(loao)
            sets["loao"] = (l_top, l_margin, None)
    _, t_top, t_margin = top2(per_artwork(data["trash_vec"], embedder))
    sets["trash"] = (t_top, t_margin, None)

    pct = lambda v, p: round(float(np.percentile(v, p)), 4) if len(v) else None
    report = {"embedder": embedder.name, "queries": {k: int(len(v[0])) for k, v in sets.items()},
              "distribution": {k: {"top_p1": pct(v[0], 1), "top_p5": pct(v[0], 5), "top_p50": pct(v[0], 50),
                                   "top_p95": pct(v[0], 95), "top_max": pct(v[0], 100),
                                   "margin_p5": pct(v[1], 5), "margin_p50": pct(v[1], 50), "margin_p95": pct(v[1], 95)}
                               for k, v in sets.items()}}
    low_default = math.floor(float(np.percentile(sets["pos_det"][0], 1)) * 20) / 20 if len(sets["pos_det"][0]) else 0.7

    def evaluate(high, gap, low):
        result = {k: outcome_counts(top, margin, correct, high, gap, low) for k, (top, margin, correct) in sets.items()}
        neg_n = result["trash"]["n"] + result["loao"]["n"]
        neg_false = result["trash"]["recognized"] + result["loao"]["recognized"]
        pos_wrong = result["pos_gt"]["recognized_wrong"] + result["pos_det"]["recognized_wrong"]
        pos_n = result["pos_gt"]["n"] + result["pos_det"]["n"]
        summary = {"neg_false_rate": round(neg_false / neg_n, 4) if neg_n else 0.0,
                   "pos_wrong_rate": round(pos_wrong / pos_n, 4) if pos_n else 0.0,
                   "pos_det_recognized_rate": round(result["pos_det"]["recognized_correct"] / result["pos_det"]["n"], 4)
                   if result["pos_det"]["n"] else None}
        return summary, result

    if args.check:
        config = load_decision_config(APP_ROOT / "config" / "s6_decision.yaml")
        summary, result = evaluate(config.high, config.margin, config.low)
        report["check"] = {"config": vars(config), **summary, "sets": result}
    else:
        rows = []
        for high, gap in itertools.product(HIGHS, MARGINS):
            summary, _ = evaluate(high, gap, low_default)
            ok = summary["neg_false_rate"] <= args.max_false and summary["pos_wrong_rate"] <= args.max_false
            rows.append((ok, summary["pos_det_recognized_rate"] or 0, high, gap, summary))
        rows.sort(key=lambda r: (r[0], r[1], r[2]), reverse=True)
        best = rows[0]
        report["low_suggested"] = low_default
        report["best"] = {"high": best[2], "margin": best[3], "meets_max_false": best[0], **best[4],
                          "sets": evaluate(best[2], best[3], low_default)[1]}
        report["top10"] = [{"high": h, "margin": g, "ok": ok, **s} for ok, _, h, g, s in rows[:10]]
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

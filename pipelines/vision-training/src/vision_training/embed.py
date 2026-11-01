"""S5: DINOv2 임베딩 DB(Offline A)를 만들고 작품 검색 정확도를 잰다.

크롭 규칙은 런타임 S3와 같다: 박스 중심에 맞춘 정사각형(긴 변 × (1 + 2·margin)), 화면 밖은 회색 패딩.
DB 이미지와 쿼리를 같은 규칙으로 잘라야 같은 작품끼리 벡터가 가까워진다.

DB 출처 (source)
- api: 박물관 사진(museum/art_NN/*.jpg)에서 S2 모델로 작품 박스를 찾아 자른 원본
- aug: api 크롭 박스를 흔들고 원근·조명·블러·저해상도·눈부심·JPEG를 무작위로 더한 사본
- site: 스냅샷 train 프레임에서 화면 중앙의 정답 박스를 자른 현장 사진 (test·val은 쓰지 않는다)

평가 쿼리는 test·val 프레임에서 겨눈 박스(중앙 0.2 이내)를 자른다.
- gt: 정답 박스, det: S2 예측에서 S3 초기값으로 고른 타깃 (정답과 IoU 0.5 미만이면 오선택으로 따로 센다)
- art_NN 쿼리는 같은 작품이 1위인지(top-1·top-5), trash 쿼리(목록 밖 전시품)는 최고 유사도만 기록해 S6 기준값에 쓴다.

실행 (GPU 서버):
    cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.embed eval \\
        --out ~/data/s2 --db ~/data/vision-db --snapshot v1_sample480 --det-run v1_sample480_yolo26n
    cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.embed export \\
        --out ~/data/s2 --db ~/data/vision-db --snapshot v1_sample480 --det-run v1_sample480_yolo26n \\
        --model dinov2_vits14 --pool cls --sources api aug site
"""

from __future__ import annotations

import argparse
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
import yaml

from vision_training.export import sha256_file

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "s5_embed.yaml"
MODELS = ("dinov2_vits14", "dinov2_vitb14")
POOLS = ("cls", "mean", "cls_mean")
DB_SETS = {"api": ("api",), "api+aug": ("api", "aug"), "site": ("site",), "api+aug+site": ("api", "aug", "site")}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
ONNX_NAME = "embed.onnx"


# --- 크롭 (apps/vision targeting과 같은 계산) ---

def square_box(box, margin: float) -> tuple[int, int, int, int]:
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    side = max(box[2] - box[0], box[3] - box[1]) * (1 + 2 * margin)
    x1, y1 = round(cx - side / 2), round(cy - side / 2)
    side = max(1, round(side))
    return x1, y1, x1 + side, y1 + side


def crop_square(image: np.ndarray, box, pad_value: int) -> np.ndarray:
    height, width = image.shape[:2]
    x1, y1, x2, y2 = box
    inner = image[max(0, y1):min(height, y2), max(0, x1):min(width, x2)]
    return cv2.copyMakeBorder(inner, max(0, -y1), max(0, y2 - height), max(0, -x1), max(0, x2 - width),
                              cv2.BORDER_CONSTANT, value=(pad_value,) * 3)


def center_distance(box, width: int, height: int) -> float:
    return math.hypot((box[0] + box[2]) / 2 / width - 0.5, (box[1] + box[3]) / 2 / height - 0.5)


def target_score(box, conf: float, width: int, height: int, sigma: float, size_full: float) -> float:
    d = center_distance(box, width, height)
    area = (box[2] - box[0]) * (box[3] - box[1]) / (width * height)
    return conf * math.exp(-d * d / (2 * sigma * sigma)) * min(1.0, area / size_full)


def pick_target(boxes: list[tuple], width: int, height: int, sigma: float, size_full: float, min_score: float = 0.0):
    """boxes: (x1, y1, x2, y2, conf). S3와 같은 점수로 가장 높은 박스, min_score 미만이면 None."""
    scored = [(target_score(b[:4], b[4], width, height, sigma, size_full), b) for b in boxes]
    if not scored:
        return None
    score, best = max(scored, key=lambda item: item[0])
    return best if score >= min_score else None


def iou(a, b) -> float:
    inter = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def read_image(path: Path) -> np.ndarray:
    image = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"이미지를 읽을 수 없습니다: {path}")
    return image


def read_truth(label: Path, width: int, height: int) -> list[tuple]:
    boxes = []
    for line in label.read_text().splitlines() if label.exists() else []:
        if line.strip():
            cx, cy, w, h = map(float, line.split()[1:5])
            boxes.append(((cx - w / 2) * width, (cy - h / 2) * height, (cx + w / 2) * width, (cy + h / 2) * height))
    return boxes


# --- 증강 ---

def augment(image: np.ndarray, box, crop: dict, cfg: dict, rng: np.random.Generator) -> np.ndarray:
    """박스를 흔들어 자른 뒤 사진 효과를 더한다. 결과는 정사각 크롭."""
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    side = max(w, h)
    cx = (x1 + x2) / 2 + rng.uniform(-1, 1) * cfg["box_shift"] * side
    cy = (y1 + y2) / 2 + rng.uniform(-1, 1) * cfg["box_shift"] * side
    scale = rng.uniform(*cfg["box_scale"])
    out = crop_square(image, square_box((cx - w * scale / 2, cy - h * scale / 2, cx + w * scale / 2, cy + h * scale / 2),
                                        crop["margin"]), crop["pad_value"])
    n = out.shape[0]
    pad = (crop["pad_value"],) * 3

    corners = np.float32([[0, 0], [n, 0], [n, n], [0, n]])
    moved = corners + rng.uniform(-1, 1, (4, 2)).astype(np.float32) * cfg["perspective"] * n
    rotation = cv2.getRotationMatrix2D((n / 2, n / 2), rng.uniform(-1, 1) * cfg["rotate_deg"], 1.0)
    matrix = np.vstack([rotation, [0, 0, 1]]) @ cv2.getPerspectiveTransform(corners, moved)
    out = cv2.warpPerspective(out, matrix, (n, n), borderMode=cv2.BORDER_CONSTANT, borderValue=pad)

    out = out.astype(np.float32) * rng.uniform(*cfg["contrast"]) + rng.uniform(*cfg["brightness"])
    out *= rng.uniform(*cfg["color_gain"], size=3)
    if rng.random() < cfg["glare_prob"]:
        yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
        gx, gy, radius = rng.uniform(0.2, 0.8) * n, rng.uniform(0.2, 0.8) * n, rng.uniform(0.08, 0.25) * n
        out += 200 * np.exp(-((xx - gx) ** 2 + (yy - gy) ** 2) / (2 * radius * radius))[..., None]
    out = np.clip(out, 0, 255).astype(np.uint8)

    sigma = rng.uniform(*cfg["blur_sigma"])
    if sigma > 0.3:
        out = cv2.GaussianBlur(out, (0, 0), sigma)
    small = int(rng.uniform(*cfg["low_res"]))
    if small < n:
        out = cv2.resize(cv2.resize(out, (small, small), interpolation=cv2.INTER_AREA), (n, n),
                         interpolation=cv2.INTER_LINEAR)
    quality = int(rng.uniform(*cfg["jpeg_quality"]))
    return cv2.imdecode(cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, quality])[1], cv2.IMREAD_COLOR)


# --- DB·쿼리 크롭 만들기 ---

def detect(detector, images: list[np.ndarray], conf: float, nms_iou: float) -> list[list[tuple]]:
    results = detector.predict(images, conf=conf, iou=nms_iou, verbose=False)
    return [[(*map(float, b.xyxy[0].tolist()), float(b.conf[0])) for b in r.boxes] for r in results]


def museum_items(museum: Path, detector, config: dict, nms_iou: float, preview: Path) -> list[dict]:
    """박물관 사진 → api 크롭 + aug 크롭. preview에 api 크롭(박스 확인용)을 저장한다."""
    crop, cfg, aug = config["crop"], config["museum"], config["augment"]
    rng = np.random.default_rng(aug["seed"])
    preview.mkdir(parents=True, exist_ok=True)
    items = []
    for group_dir in sorted(p for p in museum.iterdir() if p.is_dir()):
        for path in sorted(p for p in group_dir.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES):
            name = f"{group_dir.name}/{path.name}"
            if name in cfg.get("exclude", []):
                continue
            image = read_image(path)
            height, width = image.shape[:2]
            best = None
            if name not in cfg.get("full_image", []):
                boxes = detect(detector, [image], cfg["conf"], nms_iou)[0]
                best = pick_target(boxes, width, height, cfg["center_sigma"], cfg["size_full"])
            box = best[:4] if best else (0, 0, width, height)
            api = crop_square(image, square_box(box, crop["margin"]), crop["pad_value"])
            cv2.imwrite(str(preview / f"{group_dir.name}__{path.stem}.jpg"), api)
            items.append({"group": group_dir.name, "source": "api", "file": name, "image": api,
                          "box": [round(v, 1) for v in box], "detected": best is not None})
            for i in range(aug["per_image"]):
                items.append({"group": group_dir.name, "source": "aug", "file": f"{name}#{i}",
                              "image": augment(image, box, crop, aug, rng)})
    return items


def frame_items(dataset: Path, split: str, detector, config: dict, nms_iou: float, with_det: bool) -> list[dict]:
    """split 프레임에서 겨눈 정답 박스(gt)와, with_det이면 S2 예측 타깃(det) 크롭을 만든다."""
    crop, query = config["crop"], config["query"]
    centered_max = config["site"]["centered_max"]
    paths = sorted((dataset / "images" / split).glob("*.jpg"))
    items = []
    for start in range(0, len(paths), 32):
        batch = paths[start:start + 32]
        images = [read_image(p) for p in batch]
        predictions = detect(detector, images, query["conf"], nms_iou) if with_det else [None] * len(batch)
        for path, image, boxes in zip(batch, images, predictions):
            height, width = image.shape[:2]
            truth = read_truth(dataset / "labels" / split / f"{path.stem}.txt", width, height)
            if not truth:
                continue
            gt = min(truth, key=lambda b: center_distance(b, width, height))
            if center_distance(gt, width, height) > centered_max:
                continue
            group = path.name.split("__")[0]
            items.append({"group": group, "source": "site", "kind": "gt", "file": path.name,
                          "image": crop_square(image, square_box(gt, crop["margin"]), crop["pad_value"])})
            if with_det:
                best = pick_target(boxes, width, height, query["center_sigma"], query["size_full"], query["min_score"])
                if best is None:
                    items.append({"group": group, "kind": "det", "file": path.name, "status": "no_target"})
                else:
                    items.append({"group": group, "kind": "det", "file": path.name,
                                  "status": "hit" if iou(best[:4], gt) >= 0.5 else "wrong",
                                  "image": crop_square(image, square_box(best[:4], crop["margin"]), crop["pad_value"])})
    return items


# --- 임베딩 ---

class Embedder:
    """DINOv2 백본 + 풀링 + L2 정규화. ONNX로 내보내는 모듈과 같은 계산이다."""

    def __init__(self, name: str, pool: str, device: str):
        import torch

        self.torch = torch
        self.backbone = torch.hub.load("facebookresearch/dinov2", name).eval().to(device)
        self.pool, self.device = pool, device

    def module(self):
        torch, backbone, pool = self.torch, self.backbone, self.pool

        class Pooled(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.backbone = backbone

            def forward(self, x):
                features = self.backbone.forward_features(x)
                cls, patches = features["x_norm_clstoken"], features["x_norm_patchtokens"].mean(dim=1)
                vector = {"cls": cls, "mean": patches, "cls_mean": torch.cat([cls, patches], dim=1)}[pool]
                return torch.nn.functional.normalize(vector, dim=1)

        return Pooled().eval()


def preprocess(crops: list[np.ndarray], embed_cfg: dict) -> np.ndarray:
    """BGR 정사각 크롭 → 1×3×S×S float32 (RGB, ImageNet 정규화). 런타임도 같은 순서로 계산한다."""
    size = embed_cfg["input_size"]
    mean, std = np.float32(embed_cfg["mean"]), np.float32(embed_cfg["std"])
    batch = []
    for crop in crops:
        rgb = cv2.cvtColor(cv2.resize(crop, (size, size), interpolation=cv2.INTER_LINEAR), cv2.COLOR_BGR2RGB)
        batch.append(((rgb.astype(np.float32) / 255 - mean) / std).transpose(2, 0, 1))
    return np.stack(batch)


def embed_all(module, items: list[dict], embed_cfg: dict, device: str) -> np.ndarray:
    import torch

    vectors = []
    with torch.inference_mode():
        for start in range(0, len(items), embed_cfg["batch"]):
            x = torch.from_numpy(preprocess([i["image"] for i in items[start:start + embed_cfg["batch"]]], embed_cfg))
            vectors.append(module(x.to(device)).float().cpu().numpy())
    return np.concatenate(vectors)


def latency_ms(module, embed_cfg: dict, device: str, runs: int = 50) -> float:
    import torch

    x = torch.from_numpy(preprocess([np.zeros((300, 300, 3), np.uint8)], embed_cfg)).to(device)
    with torch.inference_mode():
        for _ in range(5):
            module(x)
        if device.startswith("cuda"):
            torch.cuda.synchronize()
        start = time.perf_counter()
        for _ in range(runs):
            module(x)
        if device.startswith("cuda"):
            torch.cuda.synchronize()
    return round((time.perf_counter() - start) / runs * 1000, 2)


# --- 검색 평가 ---

def rank_groups(query: np.ndarray, db: np.ndarray, db_groups: np.ndarray, groups: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """작품별 최고 유사도(쿼리 × 작품)와 내림차순 작품 순서."""
    sims = query @ db.T
    # DB에 사진이 없는 작품(예: api만 쓰고 사진을 뺀 작품)은 -1로 두어 1위가 될 수 없게 한다.
    per_group = np.stack([sims[:, db_groups == g].max(axis=1) if (db_groups == g).any() else np.full(len(query), -1.0)
                          for g in groups], axis=1)
    return per_group, np.argsort(-per_group, axis=1)


def auroc(positive: np.ndarray, negative: np.ndarray) -> float | None:
    if not len(positive) or not len(negative):
        return None
    return round(float((positive[:, None] > negative[None, :]).mean() + 0.5 * (positive[:, None] == negative[None, :]).mean()), 4)


def evaluate(query_vecs: np.ndarray, query_groups: list[str], db: np.ndarray, db_groups: np.ndarray,
             groups: list[str]) -> dict:
    per_group, order = rank_groups(query_vecs, db, db_groups, groups)
    q = np.array(query_groups)
    art = np.isin(q, groups)
    truth = np.array([groups.index(g) if g in groups else -1 for g in q])
    top1 = per_group[np.arange(len(q)), order[:, 0]]
    margin = top1 - per_group[np.arange(len(q)), order[:, 1]]
    correct = art & (order[:, 0] == truth)
    rank = np.array([int(np.where(order[i] == truth[i])[0][0]) if art[i] else -1 for i in range(len(q))])
    pct = lambda values, p: round(float(np.percentile(values, p)), 4) if len(values) else None
    per_art = {g: round(float(correct[q == g].mean()), 4) for g in groups if (q == g).any()}
    confusions: dict[str, int] = {}
    for i in np.where(art & ~correct)[0]:
        key = f"{q[i]}→{groups[order[i, 0]]}"
        confusions[key] = confusions.get(key, 0) + 1
    trash_top1 = top1[q == "trash"]
    return {
        "art_queries": int(art.sum()), "top1": round(float(correct[art].mean()), 4) if art.any() else None,
        "top5": round(float((rank[art] < 5).mean()), 4) if art.any() else None,
        "per_artwork_top1": per_art, "confusions": dict(sorted(confusions.items(), key=lambda kv: -kv[1])),
        # S6 기준값 참고: 맞힌 쿼리와 목록 밖(trash) 쿼리의 최고 유사도·1·2위 차이 분포
        "correct_top1_sim": {"p5": pct(top1[correct], 5), "p50": pct(top1[correct], 50)},
        "wrong_top1_sim": {"n": int((art & ~correct).sum()), "p50": pct(top1[art & ~correct], 50),
                           "p95": pct(top1[art & ~correct], 95)},
        "trash_top1_sim": {"n": int(len(trash_top1)), "p50": pct(trash_top1, 50), "p95": pct(trash_top1, 95),
                           "max": pct(trash_top1, 100)},
        "correct_margin": {"p5": pct(margin[correct], 5), "p50": pct(margin[correct], 50)},
        "trash_margin": {"p50": pct(margin[q == "trash"], 50), "p95": pct(margin[q == "trash"], 95)},
        "auroc_correct_vs_trash": auroc(top1[correct], trash_top1),
    }


def load_detector(out: Path, det_run: str):
    from ultralytics import YOLO

    return YOLO(str(out / "runs" / det_run / "weights" / "best.pt"))


def prepare(args, config: dict, preview: Path) -> dict:
    detector = load_detector(args.out, args.det_run)
    nms_iou = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "s2_data.yaml").read_text())["train"]["nms_iou"]
    dataset = args.out / "datasets" / args.snapshot
    museum = museum_items(args.db / "museum", detector, config, nms_iou, preview)
    site = [i for i in frame_items(dataset, "train", detector, config, nms_iou, with_det=False) if i["group"] != "trash"]
    queries = {split: frame_items(dataset, split, detector, config, nms_iou, with_det=True) for split in ("val", "test")}
    return {"db": museum + site, "queries": queries}


def run_eval(args, config: dict) -> None:
    import torch

    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dest = args.db / "eval"
    dest.mkdir(parents=True, exist_ok=True)
    data = prepare(args, config, dest / "museum_crops")
    db_items = data["db"]
    groups = sorted({i["group"] for i in db_items})
    counts = {s: sum(i["source"] == s for i in db_items) for s in ("api", "aug", "site")}
    report = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "snapshot": args.snapshot,
              "det_run": args.det_run, "config": config, "groups": groups, "db_counts": counts,
              "museum_boxes": [{k: i[k] for k in ("file", "box", "detected")} for i in db_items if i["source"] == "api"],
              "queries": {}, "results": {}}
    for split, items in data["queries"].items():
        det = [i for i in items if i["kind"] == "det"]
        report["queries"][split] = {
            "gt": sum(i["kind"] == "gt" for i in items),
            "det": {s: sum(i["status"] == s for i in det) for s in ("hit", "wrong", "no_target")},
        }
    for name in args.models:
        for pool in args.pools:
            embedder = Embedder(name, pool, device)
            module = embedder.module()
            key = f"{name}/{pool}"
            db_vecs = embed_all(module, db_items, config["embed"], device)
            db_groups = np.array([i["group"] for i in db_items])
            db_sources = np.array([i["source"] for i in db_items])
            entry = {"dim": int(db_vecs.shape[1]), "gpu_ms": latency_ms(module, config["embed"], device)}
            for split, items in data["queries"].items():
                for kind in ("gt", "det"):
                    chosen = [i for i in items if i["kind"] == kind and "image" in i
                              and (kind == "gt" or i["status"] == "hit")]
                    vecs = embed_all(module, chosen, config["embed"], device)
                    for db_name, sources in DB_SETS.items():
                        mask = np.isin(db_sources, sources)
                        entry[f"{split}/{kind}/{db_name}"] = evaluate(vecs, [i["group"] for i in chosen],
                                                                      db_vecs[mask], db_groups[mask], groups)
            report["results"][key] = entry
            summary = "  ".join(f"{db}={entry[f'test/gt/{db}']['top1']}" for db in DB_SETS)
            print(f"{key}: dim {entry['dim']} gpu {entry['gpu_ms']}ms | test gt top1 {summary}", flush=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (dest / f"result_{stamp}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"저장: {dest / f'result_{stamp}.json'}")


def run_export(args, config: dict) -> None:
    import onnxruntime
    import torch

    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    name = f"{args.model}_{args.pool}_{'-'.join(args.sources)}"
    dest = args.db / "models" / name
    if dest.exists():
        raise SystemExit(f"이미 내보낸 모델이 있습니다: {dest}")
    dest.mkdir(parents=True)
    data = prepare(args, config, dest / "museum_crops")
    items = [i for i in data["db"] if i["source"] in args.sources]
    embedder = Embedder(args.model, args.pool, device)
    module = embedder.module()
    vectors = embed_all(module, items, config["embed"], device).astype(np.float32)

    size = config["embed"]["input_size"]
    onnx_path = dest / ONNX_NAME
    # 위치 임베딩(518 학습)을 224용으로 늘리는 bicubic 보간은 cv2.dnn이 지원하지 않는다.
    # 입력 크기가 고정이므로 미리 계산한 값을 상수로 넣는다.
    backbone = embedder.backbone.to("cpu")
    with torch.no_grad():
        tokens = torch.zeros(1, 1 + (size // backbone.patch_size) ** 2, backbone.embed_dim)
        fixed = backbone.interpolate_pos_encoding(tokens, size, size).detach().clone()
    backbone.interpolate_pos_encoding = lambda x, w, h: fixed
    cpu_module = embedder.module().to("cpu")
    torch.onnx.export(cpu_module, torch.zeros(1, 3, size, size), str(onnx_path), opset_version=args.opset,
                      input_names=["image"], output_names=["embedding"], dynamo=False)
    session = onnxruntime.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    sample = items[:: max(1, len(items) // 64)]
    onnx_vecs = np.concatenate([session.run(None, {"image": preprocess([i["image"]], config["embed"])})[0]
                                for i in sample])
    torch_vecs = vectors[:: max(1, len(items) // 64)][:len(sample)]
    cosine = (onnx_vecs * torch_vecs).sum(axis=1)
    x = preprocess([sample[0]["image"]], config["embed"])
    for _ in range(3):
        session.run(None, {"image": x})
    start = time.perf_counter()
    for _ in range(20):
        session.run(None, {"image": x})
    cpu_ms = round((time.perf_counter() - start) / 20 * 1000, 1)

    np.save(dest / "gallery.npy", vectors)
    rows = [{"artwork_key": i["group"], "source": i["source"], "file": i["file"]} for i in items]
    (dest / "gallery.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    manifest = {
        "name": name, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": {"file": ONNX_NAME, "sha256": sha256_file(onnx_path), "bytes": onnx_path.stat().st_size,
                  "backbone": args.model, "pool": args.pool, "dim": int(vectors.shape[1]), "l2_normalized": True,
                  "input": {"shape": [1, 3, size, size], "color": "RGB", "scale": "0-1",
                            "mean": config["embed"]["mean"], "std": config["embed"]["std"],
                            "resize": "square crop → input_size, INTER_LINEAR"}},
        "gallery": {"vectors": "gallery.npy", "rows": "gallery.json", "sha256": sha256_file(dest / "gallery.npy"),
                    "count": len(rows), "sources": {s: sum(r["source"] == s for r in rows) for s in args.sources},
                    "artwork_keys": sorted({r["artwork_key"] for r in rows}),
                    "artwork_key_note": "임시 키 art_NN(원본 폴더 작품N). RAG artwork_id와 연결 전"},
        "crop": config["crop"], "source": {"snapshot": args.snapshot, "det_run": args.det_run, "augment": config["augment"]},
        "parity": {"samples": len(sample), "min_cosine_torch_vs_onnx": round(float(cosine.min()), 6)},
        "server_cpu_ms": cpu_ms,
        "versions": {"torch": torch.__version__, "onnxruntime": onnxruntime.__version__, "opset": args.opset},
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({k: manifest[k] for k in ("name", "parity", "server_cpu_ms")}, ensure_ascii=False))
    print(f"저장: {dest}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("eval", "export"))
    parser.add_argument("--out", type=Path, required=True, help="S2 runs/·datasets/가 있는 폴더 (~/data/s2)")
    parser.add_argument("--db", type=Path, required=True, help="museum/이 있고 결과를 쓸 폴더 (~/data/vision-db)")
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--det-run", required=True, help="크롭 박스를 찾을 S2 학습 이름")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--models", nargs="+", default=list(MODELS), help="eval: 비교할 백본")
    parser.add_argument("--pools", nargs="+", default=list(POOLS), choices=POOLS, help="eval: 비교할 풀링")
    parser.add_argument("--model", choices=MODELS, help="export: 백본")
    parser.add_argument("--pool", choices=POOLS, default="cls")
    parser.add_argument("--sources", nargs="+", default=["api", "aug", "site"], choices=("api", "aug", "site"))
    parser.add_argument("--opset", type=int, default=17)
    args = parser.parse_args()
    args.out, args.db = args.out.expanduser(), args.db.expanduser()
    config = yaml.safe_load(args.config.read_text())
    if args.command == "eval":
        run_eval(args, config)
    else:
        if not args.model:
            parser.error("export에는 --model이 필요합니다.")
        run_export(args, config)


if __name__ == "__main__":
    main()

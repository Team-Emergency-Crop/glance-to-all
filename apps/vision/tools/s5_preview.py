"""S2 → S3 → S5 결과 미리보기 (개발 전용): 영상·사진에서 일정 간격으로 프레임을 뽑아 결과를 그린 사진으로 저장한다.

프레임은 S1 전송 이미지와 같게 긴 변 960px로 줄이고 JPEG(q70)로 한 번 압축한 뒤 넣는다.
그림: 초록 = 다른 검출, 분홍 = S3 타깃, 왼쪽 아래 = S5에 들어간 크롭, 오른쪽 위 = 1위 작품의 DB 박물관 사진,
위쪽 글자 = 상위 3개 작품과 유사도. 글자 색은 확인용 임시 구분이다(S6 판정 전):
초록 ≥ --high, 노랑 --low~--high, 빨강 < --low(목록 밖일 가능성).
출력: <out>/<입력 이름>/<시각 또는 파일명>.jpg, 입력별 sheet.jpg(모아 보기)와 summary.json.
관람객이 찍힌 결과는 Git·외부에 올리지 않는다.

DB에 들어간 영상(작품 폴더별 이름순 마지막이 아닌 영상)은 결과가 당연히 맞게 나온다.
처음 보는 장면을 확인하려면 각 작품 폴더의 마지막 영상(test)이나 Trash 값, 새로 찍은 영상을 넣는다.

실행 (저장소 루트):
    uv run --directory apps/vision --locked python tools/s5_preview.py <영상·사진·폴더 ...> --out <결과 폴더> --every 1.0
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import cv2
import numpy as np

from glance_vision.detection import ArtifactDetector, load_detection_config
from glance_vision.embedding import ArtworkEmbedder, load_embedding_config
from glance_vision.targeting import crop_square, load_targeting_config, select_target

APP_ROOT = Path(__file__).resolve().parents[1]
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".mkv"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
GREEN, PINK, YELLOW, RED, WHITE = (80, 200, 80), (180, 105, 255), (0, 210, 255), (60, 60, 255), (255, 255, 255)


def as_s1_frame(image: np.ndarray, long_side: int, quality: int) -> np.ndarray:
    """S1 전송 이미지와 같은 크기·압축."""
    scale = long_side / max(image.shape[:2])
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    return cv2.imdecode(cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])[1], cv2.IMREAD_COLOR)


def video_frames(path: Path, every: float):
    """every초마다 (라벨, BGR 프레임)."""
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f"영상을 열 수 없습니다: {path}")
    fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, round(every * fps))
    index = 0
    while capture.grab():
        if index % step == 0:
            ok, frame = capture.retrieve()
            if ok:
                yield f"{index / fps:07.2f}s", frame
        index += 1
    capture.release()


def image_frames(paths: list[Path]):
    for path in paths:
        image = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
        if image is not None:
            yield path.stem, image


def load_thumbs(directory: Path | None) -> dict[str, np.ndarray]:
    """작품 키 → 박물관 사진 크롭(museum_crops/art_NN__*.jpg 중 첫 장)."""
    thumbs: dict[str, np.ndarray] = {}
    if directory and directory.is_dir():
        for path in sorted(directory.glob("*.jpg")):
            thumbs.setdefault(path.name.split("__")[0], cv2.imread(str(path)))
    return thumbs


def paste(canvas: np.ndarray, image: np.ndarray, x: int, y: int, size: int, color) -> None:
    tile = cv2.resize(image, (size, size), interpolation=cv2.INTER_AREA)
    canvas[y:y + size, x:x + size] = tile
    cv2.rectangle(canvas, (x, y), (x + size - 1, y + size - 1), color, 2)


def put(canvas: np.ndarray, text: str, x: int, y: int, color, scale: float = 0.6) -> None:
    cv2.putText(canvas, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), 4, cv2.LINE_AA)
    cv2.putText(canvas, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA)


def draw(frame: np.ndarray, result, crop: np.ndarray | None, matches, thumbs: dict, high: float, low: float,
         label: str, ms: float) -> np.ndarray:
    canvas = frame.copy()
    height, width = canvas.shape[:2]
    cv2.drawMarker(canvas, (width // 2, height // 2), WHITE, cv2.MARKER_CROSS, 24, 1)
    target = result.target.detection if result.target else None
    for candidate in result.candidates:
        d = candidate.detection
        color = PINK if d is target else GREEN
        cv2.rectangle(canvas, (round(d.x1), round(d.y1)), (round(d.x2), round(d.y2)), color, 3 if d is target else 1)
        put(canvas, f"{d.conf:.2f}/{candidate.score:.2f}", round(d.x1) + 3, max(16, round(d.y1) - 6), color, 0.45)
    if target is None:
        put(canvas, "NO_ARTWORK (S3 target none)", 10, 28, RED, 0.8)
    else:
        top = matches[0]
        color = GREEN if top.score >= high else YELLOW if top.score >= low else RED
        margin = top.score - matches[1].score if len(matches) > 1 else top.score
        put(canvas, f"{top.artwork_key}  {top.score:.3f}  (gap {margin:.3f})", 10, 30, color, 0.85)
        put(canvas, "   ".join(f"{m.artwork_key} {m.score:.2f}" for m in matches[1:3]), 10, 56, WHITE, 0.55)
        size = min(200, height // 3)
        paste(canvas, crop, 8, height - size - 8, size, PINK)
        if top.artwork_key in thumbs:
            paste(canvas, thumbs[top.artwork_key], width - size - 8, 8, size, color)
            put(canvas, "DB", width - size - 4, size + 2, color, 0.5)
    put(canvas, f"{label}  {ms:.0f} ms", 10, height - (min(200, height // 3) + 16 if target else 10), WHITE, 0.5)
    return canvas


def sheet(images: list[np.ndarray], columns: int = 4, tile_width: int = 480) -> np.ndarray:
    tiles = [cv2.resize(i, (tile_width, round(i.shape[0] * tile_width / i.shape[1]))) for i in images]
    tile_height = max(t.shape[0] for t in tiles)
    tiles = [cv2.copyMakeBorder(t, 0, tile_height - t.shape[0], 0, 0, cv2.BORDER_CONSTANT) for t in tiles]
    while len(tiles) % columns:
        tiles.append(np.zeros_like(tiles[0]))
    return np.vstack([np.hstack(tiles[i:i + columns]) for i in range(0, len(tiles), columns)])


def inputs(paths: list[Path]):
    """(출력 이름, 프레임 생성기) — 영상은 파일마다, 사진은 폴더(또는 낱장 묶음)마다."""
    loose = []
    for path in paths:
        if path.is_dir():
            files = sorted(path.iterdir())
            yield from ((p.stem, p) for p in files if p.suffix.lower() in VIDEO_SUFFIXES)
            images = [p for p in files if p.suffix.lower() in IMAGE_SUFFIXES]
            if images:
                yield path.name, images
        elif path.suffix.lower() in VIDEO_SUFFIXES:
            yield path.stem, path
        elif path.suffix.lower() in IMAGE_SUFFIXES:
            loose.append(path)
    if loose:
        yield "images", loose


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=Path, help="영상·사진 파일 또는 폴더")
    parser.add_argument("--out", type=Path, required=True, help="결과 폴더(입력마다 하위 폴더를 만든다)")
    parser.add_argument("--every", type=float, default=1.0, help="영상에서 프레임을 뽑는 간격(초)")
    parser.add_argument("--max-frames", type=int, default=0, help="입력마다 최대 프레임 수(0 = 제한 없음)")
    parser.add_argument("--long-side", type=int, default=960, help="S1 전송 이미지 긴 변")
    parser.add_argument("--jpeg-quality", type=int, default=70, help="S1 전송 JPEG 품질")
    parser.add_argument("--high", type=float, default=0.8, help="이 유사도 이상이면 초록(확인용 임시 구분)")
    parser.add_argument("--low", type=float, default=0.7, help="이 유사도 미만이면 빨강(목록 밖일 가능성)")
    parser.add_argument("--thumbs", type=Path, help="박물관 사진 크롭 폴더(기본: 임베딩 폴더의 museum_crops)")
    args = parser.parse_args()

    detector = ArtifactDetector(load_detection_config(APP_ROOT / "config" / "s2_detection.yaml"))
    targeting = load_targeting_config(APP_ROOT / "config" / "s3_targeting.yaml")
    embedding_config = load_embedding_config(APP_ROOT / "config" / "s5_embedding.yaml")
    embedder = ArtworkEmbedder(embedding_config)
    thumbs = load_thumbs(args.thumbs or Path(embedding_config.model_dir) / "museum_crops")
    print(f"S2 {detector.name} · S5 {embedder.name} · 썸네일 {len(thumbs)}개", flush=True)

    for name, source in inputs([p.expanduser() for p in args.paths]):
        dest = args.out.expanduser() / name
        dest.mkdir(parents=True, exist_ok=True)
        frames = video_frames(source, args.every) if isinstance(source, Path) else image_frames(source)
        rows, drawn = [], []
        for label, raw in frames:
            frame = as_s1_frame(raw, args.long_side, args.jpeg_quality)
            height, width = frame.shape[:2]
            started = time.perf_counter()
            result = select_target(detector.detect(frame), width, height, targeting)
            crop = matches = None
            if result.target is not None:
                crop = crop_square(frame, result.crop_box, targeting.pad_value)
                matches = embedder.search(crop)
            ms = (time.perf_counter() - started) * 1000
            image = draw(frame, result, crop, matches, thumbs, args.high, args.low, label, ms)
            cv2.imwrite(str(dest / f"{label}.jpg"), image, [cv2.IMWRITE_JPEG_QUALITY, 85])
            drawn.append(image)
            rows.append({"frame": label, "outcome": "TARGET" if matches else "NO_ARTWORK",
                         "detections": len(result.candidates), "elapsed_ms": round(ms, 1),
                         "target": None if result.target is None else
                         {**result.target.detection.as_dict(), "score": round(result.target.score, 4)},
                         "matches": None if matches is None else [m.as_dict() for m in matches[:3]]})
            if args.max_frames and len(rows) >= args.max_frames:
                break
        if not rows:
            print(f"{name}: 프레임 없음", flush=True)
            continue
        cv2.imwrite(str(dest / "sheet.jpg"), sheet(drawn), [cv2.IMWRITE_JPEG_QUALITY, 80])
        top1: dict[str, int] = {}
        for row in rows:
            key = row["matches"][0]["artwork_key"] if row["matches"] else "NO_ARTWORK"
            top1[key] = top1.get(key, 0) + 1
        summary = {"input": str(source if isinstance(source, Path) else [str(p) for p in source]),
                   "every_s": args.every, "frames": len(rows), "top1_counts": top1, "rows": rows}
        (dest / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
        print(f"{name}: {len(rows)}장 · 1위 {top1} → {dest}", flush=True)


if __name__ == "__main__":
    main()

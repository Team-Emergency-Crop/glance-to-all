"""2단계: split.csv 구간에서 학습용 프레임 추출(frames/, frames.csv).

- 영상은 ffmpeg로 fps만큼 뽑고(회전 반영), 긴 변 out_long_side로 줄여 JPEG로 저장한다.
  실제 Vision 입력(S1 전송 960폭 JPEG q0.7)과 같은 형태로 맞추기 위해서다.
- 흐린 프레임(구간 선명도 중앙값 × blur_ratio 미만)과 직전 저장 프레임과 거의 같은 프레임은 뺀다.
- 사진은 같은 크기·품질로 바꾸기만 한다.
frames.csv에는 뺀 프레임과 이유도 남겨 값을 조정할 때 쓴다.

실행 (pipelines/vision-training):
    uv run python -m vision_training.extract --raw ~/data/vision-raw --out ~/data/s2
"""

from __future__ import annotations

import argparse
import csv
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
import yaml

from vision_training.split import DEFAULT_CONFIG

FIELDS = ["split", "group", "source", "t_s", "file", "sharpness", "status"]
THUMB_SIZE = (32, 18)


def scaled_size(width: int, height: int, long_side: int) -> tuple[int, int]:
    """긴 변을 long_side로 맞춘 짝수 크기. 원본이 더 작으면 그대로 둔다."""
    scale = min(1.0, long_side / max(width, height))
    return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def sharpness_of(image_bgr: np.ndarray, long_side: int) -> float:
    """S1(apps/vision quality/metrics.py)과 같은 정의: BT.601 휘도의 4방향 Laplacian 분산."""
    small = cv2.resize(image_bgr, scaled_size(image_bgr.shape[1], image_bgr.shape[0], long_side),
                       interpolation=cv2.INTER_AREA).astype(np.float64)
    luma = 0.299 * small[..., 2] + 0.587 * small[..., 1] + 0.114 * small[..., 0]
    center = luma[1:-1, 1:-1]
    response = luma[1:-1, :-2] + luma[1:-1, 2:] + luma[:-2, 1:-1] + luma[2:, 1:-1] - 4.0 * center
    return float(max(0.0, response.var()))


def thumbnail(image_bgr: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, THUMB_SIZE, interpolation=cv2.INTER_AREA).astype(np.float32)


def select_frames(sharpness: list[float], thumbs: list[np.ndarray], blur_ratio: float, dedup_mad: float) -> list[str]:
    """프레임마다 'keep' / 'blur' / 'dup'. 흐림을 먼저 거른 뒤 남은 것끼리 순서대로 중복을 거른다."""
    if not sharpness:
        return []
    floor = float(np.median(sharpness)) * blur_ratio
    statuses, last = [], None
    for value, thumb in zip(sharpness, thumbs):
        if value < floor:
            statuses.append("blur")
        elif last is not None and float(np.abs(thumb - last).mean()) < dedup_mad:
            statuses.append("dup")
        else:
            statuses.append("keep")
            last = thumb
    return statuses


def read_video_frames(src: Path, start: float, end: float, fps: float, size: tuple[int, int]):
    """[start, end) 구간을 fps로 디코딩해 (t_s, BGR 프레임)을 순서대로 낸다."""
    width, height = size
    command = [
        "ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(src),
        "-vf", f"fps={fps},scale={width}:{height}:flags=area",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
    ]
    frame_bytes = width * height * 3
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        index = 0
        while chunk := process.stdout.read(frame_bytes):
            if len(chunk) < frame_bytes:
                break
            yield start + index / fps, np.frombuffer(chunk, np.uint8).reshape(height, width, 3)
            index += 1
    if process.returncode not in (0, None):
        raise RuntimeError(f"ffmpeg 실패({process.returncode}): {src}")


def process_entry(entry: dict, inventory: dict, raw: Path, out: Path, config: dict) -> list[dict]:
    src = raw / entry["path"]
    meta = inventory[entry["path"]]
    size = scaled_size(int(meta["width"]), int(meta["height"]), config["out_long_side"])
    folder = out / "frames" / entry["split"] / entry["group"]
    folder.mkdir(parents=True, exist_ok=True)
    encode = [cv2.IMWRITE_JPEG_QUALITY, config["jpeg_quality"]]

    if entry["kind"] == "photo":
        image = cv2.resize(cv2.imread(str(src)), size, interpolation=cv2.INTER_AREA)
        name = f"{src.stem}.jpg"
        cv2.imwrite(str(folder / name), image, encode)
        sharp = sharpness_of(image, config["metrics_long_side"])
        return [_row(entry, "", f"{entry['split']}/{entry['group']}/{name}", sharp, "keep")]

    frames = list(read_video_frames(src, float(entry["start_s"]), float(entry["end_s"]), config["fps"], size))
    sharpness = [sharpness_of(f, config["metrics_long_side"]) for _, f in frames]
    statuses = select_frames(sharpness, [thumbnail(f) for _, f in frames], config["blur_ratio"], config["dedup_mad"])
    rows = []
    for (t_s, frame), sharp, status in zip(frames, sharpness, statuses):
        name = f"{src.stem}_{t_s:07.2f}.jpg"
        if status == "keep":
            cv2.imwrite(str(folder / name), frame, encode)
        rows.append(_row(entry, round(t_s, 2), f"{entry['split']}/{entry['group']}/{name}" if status == "keep" else "",
                         sharp, status))
    return rows


def _row(entry: dict, t_s, file: str, sharpness: float, status: str) -> dict:
    return {"split": entry["split"], "group": entry["group"], "source": entry["path"], "t_s": t_s,
            "file": file, "sharpness": round(sharpness, 1), "status": status}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="inventory.csv·split.csv가 있는 폴더")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()

    config = yaml.safe_load(args.config.read_text())["extract"]
    raw, out = args.raw.expanduser(), args.out.expanduser()
    with (out / "inventory.csv").open() as file:
        inventory = {row["path"]: row for row in csv.DictReader(file)}
    with (out / "split.csv").open() as file:
        plan = list(csv.DictReader(file))

    with ThreadPoolExecutor(max_workers=config["jobs"]) as pool:
        results = list(pool.map(lambda e: process_entry(e, inventory, raw, out, config), plan))
    rows = [row for result in results for row in result]
    with (out / "frames.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    counts = Counter((row["split"], row["status"]) for row in rows)
    for split in ("train", "val", "test"):
        print(f"{split:5s} keep={counts[(split, 'keep')]:5d} blur={counts[(split, 'blur')]:4d} dup={counts[(split, 'dup')]:4d}")
    print(f"→ {out / 'frames'}, {out / 'frames.csv'}")


if __name__ == "__main__":
    main()

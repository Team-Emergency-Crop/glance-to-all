"""1단계: 원본 촬영 자료 목록(inventory.csv) 만들기.

원본 폴더 구조: <raw>/작품N/*.mp4|*.jpg, <raw>/Trash 값/*  (작품이 없거나 대상이 아닌 장면)
폴더 이름은 임시 키(art_NN, trash)로 바꿔 기록한다. 실제 artwork_id는 RAG와 맞춘 뒤 정한다.

실행 (pipelines/vision-training):
    uv run python -m vision_training.inventory --raw ~/data/vision-raw --out ~/data/s2
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import unicodedata
from collections import Counter
from pathlib import Path

import cv2

VIDEO_EXTS = {".mp4", ".mov"}
PHOTO_EXTS = {".jpg", ".jpeg", ".png"}
FIELDS = ["group", "kind", "path", "bytes", "sha256", "width", "height", "duration_s", "fps", "codec", "created"]


def group_key(folder_name: str) -> str:
    """'작품3' → 'art_03', 'Trash 값' → 'trash'. macOS에서 온 이름(NFD)도 NFC로 맞춰 비교한다."""
    name = unicodedata.normalize("NFC", folder_name).strip()
    if name.startswith("작품") and name[2:].isdigit():
        return f"art_{int(name[2:]):02d}"
    if name.lower().startswith("trash"):
        return "trash"
    raise ValueError(f"알 수 없는 폴더 이름입니다: {folder_name}")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_video(path: Path) -> dict:
    """ffprobe로 표시 기준(회전 반영) 해상도·길이·fps를 읽는다."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,avg_frame_rate,codec_name:stream_side_data=rotation"
            ":stream_tags=rotate:format=duration:format_tags=creation_time",
            "-of", "json", str(path),
        ],
        check=True, capture_output=True, text=True,
    )
    info = json.loads(result.stdout)
    stream = info["streams"][0]
    rotation = int(stream.get("tags", {}).get("rotate", 0))
    for side in stream.get("side_data_list", []):
        rotation = int(side.get("rotation", rotation))
    width, height = stream["width"], stream["height"]
    if abs(rotation) % 180 == 90:
        width, height = height, width
    num, den = (stream.get("avg_frame_rate") or "0/1").split("/")
    return {
        "width": width,
        "height": height,
        "duration_s": round(float(info["format"]["duration"]), 3),
        "fps": round(float(num) / float(den), 3) if float(den) else 0.0,
        "codec": stream.get("codec_name", ""),
        "created": info["format"].get("tags", {}).get("creation_time", ""),
    }


def probe_photo(path: Path) -> dict:
    image = cv2.imread(str(path))  # EXIF 회전을 반영한다.
    if image is None:
        raise ValueError(f"이미지를 읽을 수 없습니다: {path}")
    return {"width": image.shape[1], "height": image.shape[0], "duration_s": "", "fps": "", "codec": "", "created": ""}


def build_inventory(raw: Path) -> list[dict]:
    rows = []
    for folder in sorted(p for p in raw.iterdir() if p.is_dir()):
        group = group_key(folder.name)
        for path in sorted(folder.iterdir()):
            ext = path.suffix.lower()
            if ext in VIDEO_EXTS:
                kind, meta = "video", probe_video(path)
            elif ext in PHOTO_EXTS:
                kind, meta = "photo", probe_photo(path)
            else:
                continue
            rows.append({
                "group": group,
                "kind": kind,
                # 디스크의 실제 이름 그대로 둔다(macOS에서 온 한글은 NFD). 정규화하면 다음 단계에서 열 수 없다.
                "path": str(path.relative_to(raw)),
                "bytes": path.stat().st_size,
                "sha256": sha256_of(path),
                **meta,
            })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    rows = build_inventory(args.raw.expanduser())
    out = args.out.expanduser()
    out.mkdir(parents=True, exist_ok=True)
    with (out / "inventory.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    counts = Counter((row["group"], row["kind"]) for row in rows)
    for group in sorted({row["group"] for row in rows}):
        seconds = sum(float(row["duration_s"]) for row in rows if row["group"] == group and row["kind"] == "video")
        print(f"{group:8s} video={counts[(group, 'video')]:2d} ({seconds:6.1f}s) photo={counts[(group, 'photo')]:2d}")
    sizes = Counter(f"{row['kind']} {row['width']}x{row['height']}" for row in rows)
    print("해상도:", dict(sizes))
    print(f"→ {out / 'inventory.csv'} ({len(rows)}개)")


if __name__ == "__main__":
    main()

"""5단계(추출 전에 정함): 영상 파일 단위 train / val / test 분할(split.csv).

촬영이 한 번의 방문뿐이라 방문 단위로는 나눌 수 없다. 대신
- 작품 폴더(그룹)마다 이름순 마지막 영상 전체를 test로 뗀다.
- 나머지 영상은 끝 val_tail 비율을 val, 앞부분을 train으로 쓰고 사이 gap_s초는 버린다.
- 사진은 모두 train에 넣는다.
프레임 단위 무작위 분할은 거의 같은 장면이 양쪽에 들어가 점수가 부풀려지므로 쓰지 않는다.

실행 (pipelines/vision-training):
    uv run python -m vision_training.split --out ~/data/s2
"""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "s2_data.yaml"
FIELDS = ["split", "group", "kind", "path", "start_s", "end_s"]


def plan_split(rows: list[dict], val_tail: float, gap_s: float) -> list[dict]:
    if not (0 < val_tail < 1) or gap_s < 0:
        raise ValueError("0 < val_tail < 1, gap_s >= 0 이어야 합니다.")
    by_group: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_group[row["group"]].append(row)

    plan = []
    for group in sorted(by_group):
        videos = sorted((r for r in by_group[group] if r["kind"] == "video"), key=lambda r: r["path"])
        photos = sorted((r for r in by_group[group] if r["kind"] == "photo"), key=lambda r: r["path"])
        test = videos[-1:] if len(videos) >= 2 else []
        for video in videos:
            duration = float(video["duration_s"])
            if video in test:
                plan.append(_entry("test", video, 0.0, duration))
                continue
            val_start = duration * (1 - val_tail)
            plan.append(_entry("train", video, 0.0, max(0.0, val_start - gap_s)))
            plan.append(_entry("val", video, val_start, duration))
        plan.extend(_entry("train", photo, "", "") for photo in photos)
    return plan


def _entry(split: str, row: dict, start, end) -> dict:
    round3 = lambda v: round(v, 3) if isinstance(v, float) else v
    return {"split": split, "group": row["group"], "kind": row["kind"], "path": row["path"],
            "start_s": round3(start), "end_s": round3(end)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="inventory.csv가 있는 폴더")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()

    config = yaml.safe_load(args.config.read_text())["split"]
    out = args.out.expanduser()
    with (out / "inventory.csv").open() as file:
        rows = list(csv.DictReader(file))
    plan = plan_split(rows, config["val_tail"], config["gap_s"])
    with (out / "split.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(plan)

    for group in sorted({p["group"] for p in plan}):
        test = [Path(p["path"]).name for p in plan if p["group"] == group and p["split"] == "test"]
        if not test:
            print(f"주의: {group}은 영상이 2개 미만이라 test 영상이 없습니다.")
    seconds = defaultdict(float)
    for p in plan:
        if p["kind"] == "video":
            seconds[p["split"]] += float(p["end_s"]) - float(p["start_s"])
    print("영상 구간 길이(초):", {k: round(v, 1) for k, v in sorted(seconds.items())})
    print(f"→ {out / 'split.csv'}")


if __name__ == "__main__":
    main()

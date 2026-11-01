"""5단계: Label Studio 검수 프로젝트 만들기(setup)와 검수 결과를 YOLO 라벨로 내보내기(export).

Label Studio는 GPU 서버 127.0.0.1에서만 띄우고 Mac에서는 SSH 터널로 접속한다.
    ssh -N -L 8091:localhost:8091 gta_train  →  http://localhost:8091
이미지는 서버의 frames/를 로컬 파일 저장소로 연결해 보여 주며 서버 밖으로 나가지 않는다.

실행 (GPU 서버, pipelines/vision-training):
    uv run python -m vision_training.labelstudio setup  --out ~/data/s2 --token-file ~/data/label-studio/.credentials
    uv run python -m vision_training.labelstudio sample --per-group 30 --token-file ~/data/label-studio/.credentials
    uv run python -m vision_training.labelstudio export --out ~/data/s2 --token-file ~/data/label-studio/.credentials
    uv run python -m vision_training.labelstudio snapshot --name v1 --out ~/data/s2 --token-file ~/data/label-studio/.credentials
snapshot은 export한 라벨을 snapshots/<name>/에 고정 복사해 버전별 학습·비교에 쓴다.
sample은 train에서 그룹마다 고르게 고른 작업만 보이는 'train 샘플' 탭을 만든다(일부만 검수하고 먼저 학습할 때).
export는 사람이 제출(Submit)한 작업만 labels/<split>/<group>/<stem>.txt로 쓴다. 박스 없이 제출하면 빈 라벨(negative)이다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

PROJECT_TITLE = "S2 artifact 검수"
SAMPLE_VIEW = "train 샘플"
LABEL_CONFIG = """<View>
  <Header value="$split · $group · $file"/>
  <Image name="image" value="$image" zoom="true" zoomControl="true"/>
  <RectangleLabels name="label" toName="image">
    <Label value="artifact" background="#22c55e"/>
  </RectangleLabels>
</View>"""


class Client:
    def __init__(self, base: str, token: str):
        self.base, self.token = base.rstrip("/"), token

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Token {self.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=300) as response:
            raw = response.read()
        return json.loads(raw) if raw else None


def find_project(client: Client) -> dict | None:
    projects = client.call("GET", "/api/projects?page_size=1000")["results"]
    return next((p for p in projects if p["title"] == PROJECT_TITLE), None)


def setup(client: Client, out: Path) -> None:
    if find_project(client):
        raise SystemExit(f"'{PROJECT_TITLE}' 프로젝트가 이미 있습니다. 중복 가져오기를 막기 위해 멈춥니다.")
    project = client.call("POST", "/api/projects", {"title": PROJECT_TITLE, "label_config": LABEL_CONFIG})
    client.call("POST", "/api/storages/localfiles", {
        "project": project["id"], "title": "frames", "path": str(out / "frames"), "use_blob_urls": False})
    tasks = json.loads((out / "ls_tasks.json").read_text())
    # 평가 세트를 먼저 검수하도록 test → val → train 순서로 넣는다.
    order = {"test": 0, "val": 1, "train": 2}
    tasks.sort(key=lambda t: (order[t["data"]["split"]], t["data"]["file"]))
    client.call("POST", f"/api/projects/{project['id']}/import", tasks)
    print(f"프로젝트 {project['id']} '{PROJECT_TITLE}'에 {len(tasks)}장을 초안과 함께 넣었습니다.")


def spread_pick(items: list, count: int) -> list:
    """items에서 count개를 앞뒤로 고르게 뽑는다(연속 프레임은 거의 같으므로 띄엄띄엄)."""
    if count <= 0:
        return []
    if count >= len(items):
        return list(items)
    return [items[int((i + 0.5) * len(items) / count)] for i in range(count)]


def sample(client: Client, per_group: int) -> None:
    """train에서 그룹마다 per_group장(이미 검수한 것 포함)이 되도록 고르게 골라 data.sample을 표시하고,
    표시된 작업만 보이는 'train 샘플' 탭을 만든다. 다시 실행하면 부족한 만큼만 더 표시한다."""
    project = find_project(client)
    if not project:
        raise SystemExit("검수 프로젝트가 없습니다. 먼저 setup을 실행하세요.")
    tasks = client.call("GET", f"/api/projects/{project['id']}/export?exportType=JSON&download_all_tasks=true")
    by_group: dict[str, list[dict]] = {}
    for task in tasks:
        if task["data"]["split"] == "train":
            by_group.setdefault(task["data"]["group"], []).append(task)

    marked = 0
    for group, items in sorted(by_group.items()):
        items.sort(key=lambda t: t["data"]["file"])
        done = [t for t in items if any(not a.get("was_cancelled") for a in t.get("annotations", []))]
        chosen = [t for t in items if t["data"].get("sample") == "1" and t not in done]
        rest = [t for t in items if t not in done and t not in chosen]
        new = spread_pick(rest, per_group - len(done) - len(chosen))
        for task in new:
            client.call("PATCH", f"/api/tasks/{task['id']}", {"data": {**task["data"], "sample": "1"}})
        marked += len(new)
        first = min((t["id"] for t in chosen + new), default=None)
        print(f"{group:8s} 검수됨={len(done):3d} 샘플={len(chosen) + len(new):3d} 첫 작업={first}")

    views = client.call("GET", f"/api/dm/views?project={project['id']}")
    if not any(v["data"].get("title") == SAMPLE_VIEW for v in views):
        client.call("POST", "/api/dm/views", {"project": project["id"], "data": {
            "title": SAMPLE_VIEW,
            "ordering": ["tasks:id"],
            "filters": {"conjunction": "and", "items": [
                {"filter": "filter:tasks:data.sample", "operator": "equal", "type": "String", "value": "1"}]},
        }})
    print(f"새로 표시 {marked}장. Data Manager의 '{SAMPLE_VIEW}' 탭에서 Label All Tasks로 진행합니다.")


def annotation_to_lines(annotation: dict) -> list[str]:
    """Label Studio 사각형(좌상단 x·y·너비·높이, 0~100%) → YOLO 'class cx cy w h'(0~1)."""
    lines = []
    for region in annotation.get("result", []):
        if region.get("type") != "rectanglelabels":
            continue
        v = region["value"]
        clip = lambda p: max(0.0, min(1.0, p / 100))
        x1, y1 = clip(v["x"]), clip(v["y"])
        x2, y2 = clip(v["x"] + v["width"]), clip(v["y"] + v["height"])
        if x2 > x1 and y2 > y1:
            lines.append(f"0 {(x1 + x2) / 2:.6f} {(y1 + y2) / 2:.6f} {x2 - x1:.6f} {y2 - y1:.6f}")
    return lines


def export(client: Client, out: Path) -> None:
    project = find_project(client)
    if not project:
        raise SystemExit("검수 프로젝트가 없습니다. 먼저 setup을 실행하세요.")
    tasks = client.call("GET", f"/api/projects/{project['id']}/export?exportType=JSON&download_all_tasks=false")
    # 지운 작업의 옛 라벨이 남지 않도록 새 폴더에 모두 쓴 뒤 바꿔 넣는다.
    staging, target = out / "labels.tmp", out / "labels"
    shutil.rmtree(staging, ignore_errors=True)
    counts = Counter()
    for task in tasks:
        done = [a for a in task.get("annotations", []) if not a.get("was_cancelled")]
        if not done:
            continue
        latest = max(done, key=lambda a: a.get("updated_at") or a.get("created_at") or "")
        lines = annotation_to_lines(latest)
        path = staging / Path(task["data"]["file"]).with_suffix(".txt")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines))
        counts[(task["data"]["split"], "boxed" if lines else "empty")] += 1
    staging.mkdir(exist_ok=True)
    shutil.rmtree(target, ignore_errors=True)
    staging.rename(target)
    for split in ("train", "val", "test"):
        print(f"{split:5s} 검수 완료: 박스 있음={counts[(split, 'boxed')]} 빈 라벨={counts[(split, 'empty')]}")
    print(f"→ {target}")


def snapshot(client: Client, out: Path, name: str) -> None:
    """지금 검수 상태를 내보낸 뒤 snapshots/<name>/labels로 고정 복사하고 manifest.json을 남긴다.
    이후 검수를 더 해도 스냅샷은 바뀌지 않으므로, 버전별로 같은 조건에서 학습해 비교할 수 있다."""
    dest = out / "snapshots" / name
    if dest.exists():
        raise SystemExit(f"스냅샷 '{name}'이 이미 있습니다. 다른 이름을 쓰세요.")
    export(client, out)
    shutil.copytree(out / "labels", dest / "labels")
    files = sorted((dest / "labels").rglob("*.txt"))
    digest = hashlib.sha256()
    images, boxes = Counter(), Counter()
    for path in files:
        rel = path.relative_to(dest / "labels")
        text = path.read_text()
        digest.update(f"{rel}\n{text}".encode())
        key = f"{rel.parts[0]}/{rel.parts[1]}"
        images[key] += 1
        boxes[key] += sum(1 for line in text.splitlines() if line.strip())
    manifest = {
        "name": name,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "labels_sha256": digest.hexdigest(),
        "images": {split: sum(v for k, v in images.items() if k.startswith(split + "/")) for split in ("train", "val", "test")},
        "per_group": {k: {"images": images[k], "boxes": boxes[k]} for k in sorted(images)},
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"스냅샷 '{name}': {manifest['images']} → {dest}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["setup", "sample", "export", "snapshot"])
    parser.add_argument("--out", type=Path, help="frames/·ls_tasks.json이 있는 폴더 (setup·export·snapshot)")
    parser.add_argument("--per-group", type=int, default=30, help="sample: 그룹마다 맞출 train 장 수")
    parser.add_argument("--name", help="snapshot: 스냅샷 이름 (예: v1_sample480)")
    parser.add_argument("--token-file", type=Path, required=True, help="둘째 줄이 API 토큰인 파일")
    parser.add_argument("--url", default="http://127.0.0.1:8091")
    args = parser.parse_args()

    token = args.token_file.expanduser().read_text().splitlines()[1].strip()
    client = Client(args.url, token)
    if args.command == "sample":
        sample(client, args.per_group)
    elif args.out is None:
        parser.error("setup·export·snapshot에는 --out이 필요합니다.")
    elif args.command == "snapshot":
        if not args.name:
            parser.error("snapshot에는 --name이 필요합니다.")
        snapshot(client, args.out.expanduser(), args.name)
    else:
        (setup if args.command == "setup" else export)(client, args.out.expanduser())


if __name__ == "__main__":
    main()

"""8단계: 학습한 best.pt를 런타임용 ONNX로 내보내고 같은 test 평가로 PT와 결과를 맞춘다.

1. runs/<run>/weights/best.pt → models/<run>/artifact_det.onnx (입력 1×3×imgsz×imgsz, 배치 1 고정)
2. ONNX로 test를 다시 평가해 PT 결과(result.json)와 나란히 기록한다. 같은 판정이면 변환이 맞다.
   런타임(apps/vision, Intel Mac)에 GPU가 없으므로 onnxruntime CPU로 평가하고 추론 시간도 잰다.
3. models/<run>/manifest.json에 스냅샷·라벨 해시·가중치 해시·입력 규격·평가값을 남긴다.
   apps/vision은 이 manifest의 sha256으로 쓰는 모델을 확인한다.

실행 (GPU 서버):
    cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.export \\
        --out ~/data/s2 --run v1_sample480_yolo26n
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import yaml

from vision_training.split import DEFAULT_CONFIG
from vision_training.train import evaluate_test

ONNX_NAME = "artifact_det.onnx"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="runs/·datasets/·snapshots/가 있는 폴더")
    parser.add_argument("--run", required=True, help="runs/ 아래 학습 이름 (예: v1_sample480_yolo26n)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--opset", type=int, default=17)
    args = parser.parse_args()

    import onnxruntime
    import ultralytics
    from ultralytics import YOLO

    config = yaml.safe_load(args.config.read_text())["train"]
    out = args.out.expanduser()
    run_dir = out / "runs" / args.run
    result = json.loads((run_dir / "result.json").read_text())
    data_yaml = out / "datasets" / result["snapshot"] / "data.yaml"
    dest = out / "models" / args.run
    if dest.exists():
        raise SystemExit(f"이미 내보낸 모델이 있습니다: {dest}")
    dest.mkdir(parents=True)

    best = run_dir / "weights" / "best.pt"
    exported = Path(YOLO(best).export(format="onnx", imgsz=config["imgsz"], opset=args.opset, batch=1,
                                      dynamic=False, simplify=True, device="cpu"))
    onnx_path = dest / ONNX_NAME
    shutil.move(exported, onnx_path)

    session = onnxruntime.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    output_shape = session.get_outputs()[0].shape
    end2end = session.get_modelmeta().custom_metadata_map.get("end2end") == "True"
    onnx_model = YOLO(onnx_path, task="detect")
    # device를 cpu로 두어야 ultralytics가 onnxruntime-gpu를 설치하려 하지 않는다.
    onnx_cpu = evaluate_test(onnx_model, data_yaml, config, "cpu", dest / "eval", batch=1)
    keys = ("map50", "map50_95", "center_hit", "negative_fp")
    compare = {k: {"pt": result[k], "onnx": onnx_cpu[k]} for k in keys}

    snapshot_manifest = json.loads((out / "snapshots" / result["snapshot"] / "manifest.json").read_text())
    manifest = {
        "name": args.run,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "file": ONNX_NAME,
        "sha256": sha256_file(onnx_path),
        "bytes": onnx_path.stat().st_size,
        "classes": ["artifact"],
        "input": {"shape": [1, 3, config["imgsz"], config["imgsz"]], "color": "RGB", "scale": "0~1",
                  "resize": "letterbox (긴 변을 imgsz에 맞추고 회색 114로 채움)"},
        # end2end가 아니면 NMS가 없으므로 런타임이 conf 필터 후 nms_iou로 NMS를 한다.
        "output": {"shape": output_shape, "end2end": end2end,
                   "layout": "x1, y1, x2, y2, conf, class (N개)" if end2end
                   else "4+클래스 수 × 후보: cx, cy, w, h (입력 픽셀), 클래스별 score"},
        "conf": config["conf"],
        "nms_iou": config["nms_iou"],
        "opset": args.opset,
        "source": {"weights": str(best.relative_to(out)), "weights_sha256": sha256_file(best),
                   "snapshot": result["snapshot"], "labels_sha256": snapshot_manifest["labels_sha256"],
                   "base_model": result["model"], "epochs_run": result["epochs_run"],
                   "train_images": result["train_images"]},
        "versions": {"ultralytics": ultralytics.__version__, "onnxruntime": onnxruntime.__version__},
        "test": {"pt_gpu": {k: result[k] for k in (*keys, "infer_ms")}, "onnx_cpu": onnx_cpu},
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({"compare": compare, "infer_ms": {"pt_gpu": result["infer_ms"], "onnx_cpu": onnx_cpu["infer_ms"]}},
                     ensure_ascii=False, indent=2))
    print(f"→ {onnx_path}")


if __name__ == "__main__":
    main()

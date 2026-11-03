#!/usr/bin/env python3
"""Ask the training account to snapshot its inbox for this checkout's model paths."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

import yaml


def layout(repo):
    app = repo / "apps/vision"
    config = app / "config"
    detection = yaml.safe_load((config / "s2_detection.yaml").read_text())["detection"]["model"]
    embedding = yaml.safe_load((config / "s5_embedding.yaml").read_text())["embedding"]["model_dir"]

    def relative(value):
        path = Path(value)
        if path.is_absolute():
            return path.relative_to("/app/data/artifacts/vision").as_posix()
        return (app / path).resolve().relative_to(repo / "data/artifacts/vision").as_posix()

    return {"detection_model": relative(detection), "embedding_dir": relative(embedding)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--target", required=True)
    parser.add_argument("--port", default="22")
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--known-hosts", type=Path, required=True)
    args = parser.parse_args()
    request = layout(args.repo.resolve())
    result = subprocess.run(
        ["ssh", "-T", "-i", str(args.identity.expanduser()), "-p", args.port,
         "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", f"UserKnownHostsFile={args.known_hosts.expanduser()}", "-o", "ConnectTimeout=10",
         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
         args.target, "publish-vision-models"],
        input=json.dumps(request), stdout=subprocess.PIPE, text=True, check=True,
    )
    response = json.loads(result.stdout)
    release = Path(response["release"])
    if not release.is_absolute() or not release.is_dir():
        raise ValueError("Training account did not return a readable release directory")
    state = "reused" if response["reused"] else "created"
    print(f"Vision inbox snapshot {state}: {release}", file=sys.stderr)
    print(release)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Publish a checked detection/embedding pair as gta_training, without sudo."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import uuid4


def filename(value):
    if not isinstance(value, str) or not value or Path(value).name != value or value in (".", ".."):
        raise ValueError(f"Manifest file must be a plain filename: {value!r}")
    return value


def verify(path, expected):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise ValueError(f"SHA256 mismatch: {path}")


def copy_bundle(source, destination, kind):
    destination.mkdir(parents=True)
    shutil.copyfile(source / "manifest.json", destination / "manifest.json")
    manifest = json.loads((destination / "manifest.json").read_text())
    if kind == "detection":
        model = filename(manifest["file"])
        files = [model]
        checks = [(model, manifest["sha256"])]
    else:
        model, gallery = manifest["model"], manifest["gallery"]
        files = [filename(model["file"]), filename(gallery["vectors"]), filename(gallery["rows"])]
        checks = [(files[0], model["sha256"]), (files[1], gallery["sha256"])]
    for name in files:
        shutil.copyfile(source / name, destination / name)
    for name, expected in checks:
        verify(destination / name, expected)
    if kind == "embedding":
        rows = json.loads((destination / files[2]).read_text())
        if len(rows) != manifest["gallery"]["count"]:
            raise ValueError("Embedding gallery row count does not match manifest")


def share(path, directory):
    os.chmod(path, 0o2750 if directory else 0o640)
    subprocess.run(
        ["setfacl", "-m", f"u:gta_deploy:{'r-x' if directory else 'r--'}", str(path)],
        check=True,
    )


def main():
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("detection", nargs="?", type=Path,
                        default=home / "data/s2/models/v1_sample480_yolo26n")
    parser.add_argument("embedding", nargs="?", type=Path,
                        default=home / "data/vision-db/models/dinov2_vits14_cls_api-site")
    args = parser.parse_args()
    os.umask(0o027)
    root = home / "shared/vision-models"
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    # Traversal must not expose the originally world-readable training data by known path.
    if (home / "data").is_dir():
        subprocess.run(["setfacl", "-m", "u:gta_deploy:---", str(home / "data")], check=True)
    # Only traversal on the home itself; no access to its directory listing.
    subprocess.run(["setfacl", "-m", "u:gta_deploy:--x", str(home)], check=True)
    for path in (home / "shared", root, releases):
        share(path, directory=True)
    with (root / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = root / "current"
        if current.exists() and not current.is_symlink():
            raise ValueError(f"Refusing to replace a non-symlink: {current}")
        staging = Path(tempfile.mkdtemp(prefix=".incoming-", dir=releases))
        link = root / f".current-{uuid4().hex}"
        try:
            copy_bundle(args.detection, staging / "detection" / args.detection.name, "detection")
            copy_bundle(args.embedding, staging / "embedding" / args.embedding.name, "embedding")
            for path in [staging, *staging.rglob("*")]:
                share(path, directory=path.is_dir())
            version = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
            release = releases / version
            staging.rename(release)
            link.symlink_to(Path("releases") / version)
            os.replace(link, current)
            print(f"Published: {release}")
            print(f"VISION_MODELS_HOST_PATH={current}")
            print(f"VISION_MODELS_GID={release.stat().st_gid}")
            print("Deploy/recreate Vision to activate this release. Older releases are retained.")
        finally:
            if staging.exists():
                shutil.rmtree(staging)
            link.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

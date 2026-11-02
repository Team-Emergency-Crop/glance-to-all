#!/usr/bin/env python3
"""CD-only snapshot of gta_training's fixed model inbox; stdin/stdout are JSON."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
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


def copy_bundle(source, destination, kind, expected_model=None):
    destination.mkdir(parents=True)
    shutil.copyfile(source / "manifest.json", destination / "manifest.json")
    manifest = json.loads((destination / "manifest.json").read_text())
    if kind == "detection":
        model = filename(manifest["file"])
        if model != expected_model:
            raise ValueError(f"Detection filename {model!r} must match app config {expected_model!r}")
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


def relative_path(value, prefix):
    if not isinstance(value, str):
        raise ValueError("Model target must be a relative path")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or len(path.parts) < 2 or path.parts[0] != prefix:
        raise ValueError(f"Invalid {prefix} target: {value!r}")
    return path


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.stat().st_size.to_bytes(8, "big"))
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def main():
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, action="store_true")
    parser.parse_args()
    if os.environ.get("SSH_ORIGINAL_COMMAND", "publish-vision-models") != "publish-vision-models":
        raise ValueError("This SSH key only permits publish-vision-models")
    raw_request = sys.stdin.read(4097)
    if len(raw_request) > 4096:
        raise ValueError("Model layout request is too large")
    request = json.loads(raw_request)
    detection_target = relative_path(request["detection_model"], "detection")
    embedding_target = relative_path(request["embedding_dir"], "embedding")
    # Resolve links once; source directory names do not determine deployment paths.
    inbox = home / "deploy-models/vision"
    detection_source = (inbox / "detection").resolve(strict=True)
    embedding_source = (inbox / "embedding").resolve(strict=True)
    if not detection_source.is_dir() or not embedding_source.is_dir():
        raise ValueError("Both model inbox entries must be directories or links to directories")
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
            copy_bundle(detection_source, staging / detection_target.parent, "detection", detection_target.name)
            copy_bundle(embedding_source, staging / embedding_target, "embedding")
            fingerprint = tree_digest(staging)
            release = releases / ("sha256-" + fingerprint)
            reused = release.exists()
            if reused:
                if tree_digest(release) != fingerprint:
                    raise ValueError("Previously published release was modified; refusing reuse")
            else:
                for path in [staging, *staging.rglob("*")]:
                    share(path, directory=path.is_dir())
                staging.rename(release)
            link.symlink_to(Path("releases") / release.name)
            os.replace(link, current)
            print(json.dumps({"release": str(release), "gid": release.stat().st_gid, "reused": reused}))
        finally:
            if staging.exists():
                shutil.rmtree(staging)
            link.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

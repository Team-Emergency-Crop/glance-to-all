import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def uv_binary() -> str:
    command = os.getenv("UV_BIN") or shutil.which("uv")
    if command:
        return command
    fallback = Path.home() / ".local/bin/uv"
    if fallback.is_file():
        return str(fallback)
    raise SystemExit("uv가 필요합니다. https://docs.astral.sh/uv/getting-started/installation/")


def run(command: list[str], cwd: Path = ROOT) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=cwd, check=True)

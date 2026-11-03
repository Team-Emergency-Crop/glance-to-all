"""Persist the CD Gemini key list without changing other Core settings."""

import os
from pathlib import Path
import re
import sys
import tempfile


def write_core_env(path: Path) -> None:
    keys = ",".join(key.strip() for key in os.environ.get("GEMINI_API_KEYS", "").split(","))
    if not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+(?:,[A-Za-z0-9._~+/=:-]+)*", keys):
        raise ValueError("GEMINI_API_KEYS must contain comma-separated keys without spaces or quotes")

    existing = path.read_bytes().decode("utf-8") if path.exists() else ""
    assignment = re.compile(r"^\s*(?:export\s+)?GEMINI_API_KEYS\s*=")
    preserved = "".join(
        line for line in existing.splitlines(keepends=True) if not assignment.match(line)
    )
    if preserved and not preserved.endswith("\n"):
        preserved += "\n"
    content = f"{preserved}GEMINI_API_KEYS={keys}\n"

    # A same-directory replacement is atomic and mkstemp creates mode 0600.
    fd, temporary = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


if __name__ == "__main__":
    try:
        write_core_env(Path(sys.argv[1]))
    except ValueError as error:
        sys.exit(str(error))

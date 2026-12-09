"""Build and apply the allowlisted application environment used by CD."""

import base64
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
# Compose owns service addresses and listening ports.
COMPOSE_SETTINGS = {"CORE_HOST", "CORE_PORT", "VISION_ADDRESS", "VISION_HOST", "VISION_PORT", "TURN_RECORD_DB"}
# CD owns these opt-in switches: deleting the Variable must also clear the server value.
RESET_WHEN_UNSET = {"TTS_AUDIO_DIR", "FRAME_SAVE_DIR"}


def example_settings(app):
    settings = {}
    for line in (ROOT / "apps" / app / ".env.example").read_text().splitlines():
        match = re.fullmatch(r"(#\s*)?([A-Z][A-Z0-9_]*)=(.*)", line)
        if match and match[2] not in COMPOSE_SETTINGS:
            settings[match[2]] = "" if match[1] else match[3]
    return settings


def normalize(name, value):
    if name == "GEMINI_API_KEYS":
        value = ",".join(key.strip() for key in value.split(","))
        if (not value or any(not key for key in value.split(","))
                or any(char.isspace() or char in "\"'\\$" for char in value)):
            raise ValueError("GEMINI_API_KEYS contains an empty key")
    else:
        value = value.strip()
    if any(char in value for char in ("\n", "\r", "\0")):
        raise ValueError(f"{name} must be a single-line value")
    return value


def build_payload():
    secrets = json.loads(os.environ["DEPLOY_SECRETS_JSON"])
    variables = json.loads(os.environ["DEPLOY_VARIABLES_JSON"])
    payload = {}
    for app in ("core", "vision"):
        values = {}
        for name, default in example_settings(app).items():
            if name.endswith(("_API_KEY", "_API_KEYS")):
                value = secrets.get(name, "")
                if not value:
                    continue
            elif name in variables:
                value = variables[name]
            elif default or name in RESET_WHEN_UNSET:
                value = default
            else:
                continue
            values[name] = normalize(name, value)
        payload[app] = values
    if not any(payload["core"].get(name) for name in ("GEMINI_API_KEYS", "GEMINI_API_KEY")):
        raise ValueError("Set the GEMINI_API_KEYS or GEMINI_API_KEY GitHub Secret")
    return payload


def write_values(path, values):
    # Validate everything before touching the original file.
    values = {name: normalize(name, value) for name, value in values.items()}
    existing = path.read_bytes().decode("utf-8") if path.exists() else ""
    assignment = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=")
    preserved = []
    for line in existing.splitlines(keepends=True):
        match = assignment.match(line)
        if not match or match[1] not in values:
            preserved.append(line)
    content = "".join(preserved)
    if content and not content.endswith("\n"):
        content += "\n"
    for name, value in values.items():
        # Compose treats single-quoted values literally, including dollar signs.
        if not re.fullmatch(r"[A-Za-z0-9._~+/=,:-]*", value):
            value = "'" + value.replace("'", "\\'") + "'"
        content += f"{name}={value}\n"
    fd, temporary = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_core_env(path):
    # Also support existing local deployments that export the Gemini list.
    value = normalize("GEMINI_API_KEYS", os.environ.get("GEMINI_API_KEYS", ""))
    if not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+(?:,[A-Za-z0-9._~+/=:-]+)*", value):
        raise ValueError("GEMINI_API_KEYS must contain comma-separated keys without spaces or quotes")
    write_values(path, {"GEMINI_API_KEYS": value})


def apply_payload():
    payload = json.loads(base64.b64decode(os.environ["DEPLOY_ENV_B64"], validate=True))
    # Check the full payload before updating either app.
    for app, values in payload.items():
        if app not in ("core", "vision") or not isinstance(values, dict):
            raise ValueError("Invalid application environment payload")
        allowed = example_settings(app)
        for name, value in values.items():
            if name not in allowed or not isinstance(value, str):
                raise ValueError("Unexpected application environment setting")
            normalize(name, value)
    for app, values in payload.items():
        if values:
            write_values(ROOT / "apps" / app / ".env", values)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--encode"]:
            print(base64.b64encode(json.dumps(build_payload()).encode()).decode())
        elif "DEPLOY_ENV_B64" in os.environ:
            apply_payload()
        else:
            write_core_env(Path(sys.argv[1]))
    except (ValueError, TypeError, KeyError):
        sys.exit("Invalid deployment environment. Check the configured variable names and single-line values.")

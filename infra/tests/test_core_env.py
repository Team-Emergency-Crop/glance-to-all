import base64
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
KEYS = "AQ.test-key_1,AQ.test-key_2"


class CoreEnvTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / ".env"

    def write(self, keys=KEYS):
        return subprocess.run(
            [sys.executable, str(ROOT / "infra/write-core-env.py"), str(self.path)],
            env={**os.environ, "GEMINI_API_KEYS": keys},
            capture_output=True, text=True,
        )

    def test_creates_private_env_without_logging_keys(self):
        result = self.write()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.path.read_text(), f"GEMINI_API_KEYS={KEYS}\n")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(result.stdout + result.stderr, "")

    def test_preserves_other_settings_and_replaces_all_key_assignments(self):
        preserved = '# comment\r\nRAG_LLM_API_KEY=keep\r\nGEMINI_API_KEY=legacy\r\n'
        self.path.write_bytes((preserved + 'GEMINI_API_KEYS=old\n export GEMINI_API_KEYS = stale\n').encode())
        result = self.write()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.path.read_bytes(), (preserved + f"GEMINI_API_KEYS={KEYS}\n").encode())
        self.assertEqual(list(self.root.glob(".env-*")), [])

    def test_appends_after_missing_final_newline_and_is_idempotent(self):
        self.path.write_text("VOICE_TIMEOUT_SECONDS=45")
        self.assertEqual(self.write().returncode, 0)
        expected = self.path.read_bytes()
        self.assertEqual(self.write().returncode, 0)
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertTrue(expected.startswith(b"VOICE_TIMEOUT_SECONDS=45\n"))

    def test_invalid_keys_leave_existing_file_untouched(self):
        original = b"GEMINI_API_KEYS=existing\nOTHER=keep\n"
        self.path.write_bytes(original)
        for keys in ("", "key1,", '"key1,key2"', "key1\nOTHER=injected", "$(echo bad)"):
            with self.subTest(keys=keys):
                result = self.write(keys)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.path.read_bytes(), original)
                if keys:
                    self.assertNotIn(keys, result.stdout + result.stderr)

    def test_normalizes_pasted_whitespace(self):
        result = self.write(" \r\n AQ.test-key_1,\t AQ.test-key_2\r\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.path.read_text(), f"GEMINI_API_KEYS={KEYS}\n")


class WorkflowTransportTests(unittest.TestCase):
    """Run the actual CD step with a local SSH substitute and a legacy receiver."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.remote = self.root / "remote"
        self.remote.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text(
            '#!/bin/bash\n'
            'printf "%s\\n" "${!#}" >> "$SSH_COMMAND_LOG"\n'
            'exec sh -c "${!#}"\n'
        )
        ssh.chmod(0o700)
        self.receiver = self.remote / "receive.sh"
        # Match the existing SHA + raw bundle interface; --check must not change files.
        self.receiver.write_text(
            '#!/bin/bash\nset -euo pipefail\n'
            'if [[ "$1" == --check ]]; then exit 0; fi\n'
            "python3 -c 'import os,json,base64; print(json.loads(base64.b64decode(os.environ[\"DEPLOY_ENV_B64\"]))[\"core\"][\"GEMINI_API_KEYS\"], end=\"\")' > \"$REMOTE_DIR/received-keys\"\n"
            'cat > "$REMOTE_DIR/source.bundle"\n'
        )
        self.script = textwrap.dedent(
            (ROOT / ".github/workflows/cd.yml").read_text().rsplit("        run: |\n", 1)[1]
        )

    def run_step(self, *, keys=KEYS, check_only="false"):
        return subprocess.run(
            ["bash", "-c", self.script], cwd=ROOT,
            env={
                **os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                "DEPLOY_HOST": "local-test", "DEPLOY_PORT": "22", "DEPLOY_USER": "test",
                "DEPLOY_SCRIPT": str(self.receiver), "SSH_PRIVATE_KEY": "dummy-private-key",
                "SSH_KNOWN_HOSTS": "dummy-host-key",
                "DEPLOY_SECRETS_JSON": json.dumps({"GEMINI_API_KEYS": keys}),
                "DEPLOY_VARIABLES_JSON": "{}",
                "SOURCE_SHA": "0" * 40, "GITHUB_EVENT_NAME": "workflow_dispatch",
                "CHECK_ONLY": check_only, "RUNNER_TEMP": str(self.root),
                "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
                "SSH_COMMAND_LOG": str(self.root / "commands"), "REMOTE_DIR": str(self.remote),
            }, capture_output=True, text=True,
        )

    def test_keys_and_binary_bundle_arrive_without_keys_in_command_or_logs(self):
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.remote / "received-keys").read_text(), KEYS)
        self.assertEqual((self.remote / "source.bundle").read_bytes(), (self.root / "source.bundle").read_bytes())
        self.assertNotIn(KEYS, (self.root / "commands").read_text() + result.stdout + result.stderr)

    def test_check_only_does_not_require_or_write_keys(self):
        result = self.run_step(keys="", check_only="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.remote / "received-keys").exists())
        self.assertFalse((self.root / "source.bundle").exists())

    def test_missing_or_invalid_secret_stops_before_ssh(self):
        for keys in ("", '"key1,key2"', "key1\nOTHER=injected"):
            with self.subTest(keys=keys):
                result = self.run_step(keys=keys)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "commands").exists())

    def test_normalizes_pasted_whitespace_before_transmitting(self):
        result = self.run_step(keys=" \r\n AQ.test-key_1,\t AQ.test-key_2\r\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.remote / "received-keys").read_text(), KEYS)


class DeploymentSettingsTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("deployment_env", ROOT / "infra/write-core-env.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_example_allowlist_secrets_variables_and_defaults(self):
        secrets = {
            "GEMINI_API_KEYS": KEYS,
            "RAG_EMBEDDING_API_KEY": "embedding-test",
            "RAG_LLM_API_KEY": "llm-test",
            "RAG_DECISION_API_KEY": "decision-test",
            "DEPLOY_SSH_KEY": "must-not-transfer",
        }
        variables = {"RAG_TIMEOUT_SECONDS": "45", "VISION_ADDRESS": "wrong", "WEB_BIND": "0.0.0.0"}
        with patch.dict(os.environ, DEPLOY_SECRETS_JSON=json.dumps(secrets),
                        DEPLOY_VARIABLES_JSON=json.dumps(variables)):
            payload = self.module.build_payload()
        self.assertEqual(payload["core"]["RAG_QDRANT_URL"], "http://qdrant:6333")
        self.assertEqual(payload["core"]["RAG_TIMEOUT_SECONDS"], "45")
        for name in ("RAG_EMBEDDING_API_KEY", "RAG_LLM_API_KEY", "RAG_DECISION_API_KEY"):
            self.assertEqual(payload["core"][name], secrets[name])
        for name in ("DEPLOY_SSH_KEY", "VISION_ADDRESS", "WEB_BIND", "RAG_QDRANT_API_KEY"):
            self.assertNotIn(name, payload["core"])
        self.assertEqual(payload["vision"], {})

    def test_apply_both_apps_and_reject_unexpected_keys_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for app in ("core", "vision"):
                path = root / "apps" / app
                path.mkdir(parents=True)
                (path / ".env.example").write_text((ROOT / "apps" / app / ".env.example").read_text())
            core_env = root / "apps/core/.env"
            core_env.write_text("RAG_QDRANT_API_KEY=existing\nOTHER=keep\n")
            payload = {"core": {"RAG_LLM_API_KEY": "llm-test"},
                       "vision": {"VISION_DETECTION_MODEL": "/app/custom.onnx"}}
            encoded = base64.b64encode(json.dumps(payload).encode()).decode()
            with patch.object(self.module, "ROOT", root), patch.dict(os.environ, DEPLOY_ENV_B64=encoded):
                self.module.apply_payload()
            self.assertIn("RAG_QDRANT_API_KEY=existing", core_env.read_text())
            self.assertIn("RAG_LLM_API_KEY=llm-test", core_env.read_text())
            self.assertIn("VISION_DETECTION_MODEL=/app/custom.onnx", (root / "apps/vision/.env").read_text())
            original = core_env.read_bytes()
            payload["vision"]["UNEXPECTED"] = "bad"
            encoded = base64.b64encode(json.dumps(payload).encode()).decode()
            with patch.object(self.module, "ROOT", root), patch.dict(os.environ, DEPLOY_ENV_B64=encoded):
                with self.assertRaises(ValueError):
                    self.module.apply_payload()
            self.assertEqual(core_env.read_bytes(), original)

    def test_tts_variable_enable_delete_and_empty_value_reach_server_env(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for app in ("core", "vision"):
                path = root / "apps" / app
                path.mkdir(parents=True)
                (path / ".env.example").write_text((ROOT / "apps" / app / ".env.example").read_text())
            core_env = root / "apps/core/.env"
            core_env.write_text("OTHER=keep\nRAG_QDRANT_API_KEY=existing\nTTS_AUDIO_DIR=/old\n export TTS_AUDIO_DIR = /stale\n")
            audio = root / "tts/existing.wav"
            audio.parent.mkdir()
            audio.write_bytes(b"existing recording")
            # Deleting the Variable is different from explicitly sending an empty value.
            for variables, expected in (
                ({"TTS_AUDIO_DIR": "/data/tts"}, "/data/tts"),
                ({}, ""),
                ({"TTS_AUDIO_DIR": "/data/tts"}, "/data/tts"),
                ({"TTS_AUDIO_DIR": ""}, ""),
            ):
                with self.subTest(variables=variables):
                    with patch.object(self.module, "ROOT", root), patch.dict(
                        os.environ,
                        DEPLOY_SECRETS_JSON=json.dumps({"GEMINI_API_KEYS": KEYS}),
                        DEPLOY_VARIABLES_JSON=json.dumps(variables),
                    ):
                        payload = self.module.build_payload()
                        self.assertEqual(payload["core"]["TTS_AUDIO_DIR"], expected)
                        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
                        with patch.dict(os.environ, DEPLOY_ENV_B64=encoded):
                            self.module.apply_payload()
                    content = core_env.read_text()
                    self.assertEqual(content.count("TTS_AUDIO_DIR="), 1)
                    self.assertIn(f"TTS_AUDIO_DIR={expected}\n", content)
                    self.assertIn("OTHER=keep\n", content)
                    self.assertIn("RAG_QDRANT_API_KEY=existing\n", content)
                    self.assertEqual(audio.read_bytes(), b"existing recording")


if __name__ == "__main__":
    unittest.main()

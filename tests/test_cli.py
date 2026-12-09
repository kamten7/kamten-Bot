import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kamten.settings import SettingsError, load_settings


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        env = os.environ.copy()
        for key in ("KAMTEN_SESSION", "KAMTEN_LOG_LEVEL"):
            env.pop(key, None)
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-B", "-m", "kamten", *args],
            capture_output=True,
            encoding="utf-8",
            env=env,
            timeout=10,
        )

    def test_doctor_and_offline_reply(self):
        doctor = self.run_cli("doctor")
        self.assertEqual(doctor.returncode, 0)
        result = self.run_cli("chat", "你好")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "你好，我在。今天想聊点什么？")

    def test_invalid_configuration_is_reported_without_echoing_value(self):
        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "invalid.toml"
            config.write_text('log_level = "sensitive-value"\n', encoding="utf-8")
            result = self.run_cli("--config", str(config), "doctor")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("log_level", result.stderr)
        self.assertNotIn("sensitive-value", result.stderr)

    def test_environment_overrides_file(self):
        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "settings.toml"
            config.write_text('session = "from-file"\n', encoding="utf-8")
            result = load_settings(config, {"KAMTEN_SESSION": "from-env"})
        self.assertEqual(result.session, "from-env")
        with self.assertRaisesRegex(SettingsError, "session"):
            load_settings(None, {"KAMTEN_SESSION": " "})

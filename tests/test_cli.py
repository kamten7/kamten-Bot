import json
import os
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from kamten.config.settings import SettingsError, load_settings


class CliTests(unittest.TestCase):
    def run_cli(self, *args, config=None):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("KAMTEN_")
        }
        env.update(config or {})
        env["PYTHONIOENCODING"] = "utf-8"
        env["NO_PROXY"] = "127.0.0.1"
        return subprocess.run(
            [sys.executable, "-B", "-m", "kamten", *args],
            capture_output=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )

    def test_doctor_and_offline_reply(self):
        doctor = self.run_cli("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        result = self.run_cli("chat", "你好")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "你好，我在。今天想聊点什么？")

    def test_offline_tool_demo(self):
        result = self.run_cli("chat", "统计字符：你好")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "这段文字有 2 个字符。")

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

    def test_http_failover_and_tool_round_trip(self):
        requests = []

        class LocalModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body))
                if self.path.startswith("/primary/"):
                    self.send_error(429)
                    return
                if body["messages"][-1]["role"] == "tool":
                    result = json.loads(body["messages"][-1]["content"])
                    answer = {"content": f"共 {result['data']['characters']} 个字符。"}
                else:
                    answer = {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "count-1",
                                "type": "function",
                                "function": {
                                    "name": "count_text",
                                    "arguments": '{"text":"hello"}',
                                },
                            }
                        ],
                    }
                response = json.dumps({"choices": [{"message": answer}]}).encode(
                    "utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), LocalModelHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                result = self.run_cli(
                    "chat",
                    "统计 hello",
                    config={
                        "KAMTEN_MODEL": "primary-model",
                        "KAMTEN_BASE_URL": f"{base}/primary/v1",
                        "KAMTEN_FALLBACK_MODEL": "backup-model",
                        "KAMTEN_FALLBACK_BASE_URL": f"{base}/backup/v1",
                        "KAMTEN_MODEL_RETRIES": "0",
                    },
                )
            finally:
                server.shutdown()
                thread.join(timeout=2)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "共 5 个字符。")
        self.assertEqual(
            [payload["model"] for _, payload in requests],
            ["primary-model", "backup-model", "primary-model", "backup-model"],
        )
        self.assertEqual(requests[-1][1]["messages"][-1]["tool_call_id"], "count-1")

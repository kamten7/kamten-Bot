"""验证命令行入口、配置覆盖和模型工具的完整链路。"""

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
    """覆盖当前用户可直接运行的命令行场景。"""

    def run_cli(self, *args, config=None):
        """在独立子进程运行命令，隔离宿主机模型配置并返回命令结果。"""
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
        """验证自检成功，以及离线问候内容符合预期。"""
        doctor = self.run_cli("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        result = self.run_cli("chat", "你好")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "你好，我在。今天想聊点什么？")

    def test_offline_tool_demo(self):
        """验证离线字符统计能经过工具执行并生成回复。"""
        result = self.run_cli("chat", "统计字符：你好")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "这段文字有 2 个字符。")

    def test_invalid_configuration_is_reported_without_echoing_value(self):
        """验证配置错误只提示字段，不显示用户填写的值。"""
        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "invalid.toml"
            config.write_text('log_level = "sensitive-value"\n', encoding="utf-8")
            result = self.run_cli("--config", str(config), "doctor")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("log_level", result.stderr)
            self.assertNotIn("sensitive-value", result.stderr)

            config.write_text(
                '[model]\napi_key = ["sensitive-value"]\n', encoding="utf-8"
            )
            result = self.run_cli("--config", str(config), "doctor")
            self.assertEqual(result.returncode, 2)
            self.assertIn("model.api_key", result.stderr)
            self.assertNotIn("sensitive-value", result.stderr)

    def test_environment_overrides_file(self):
        """验证环境变量优先于配置文件，并拒绝空会话。"""
        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "settings.toml"
            config.write_text('session = "from-file"\n', encoding="utf-8")
            result = load_settings(config, {"KAMTEN_SESSION": "from-env"})
        self.assertEqual(result.session, "from-env")
        with self.assertRaisesRegex(SettingsError, "session"):
            load_settings(None, {"KAMTEN_SESSION": " "})

    def test_http_failover_and_tool_round_trip(self):
        """验证文件凭据、环境变量覆盖、限流切换和工具结果回传。"""
        requests = []

        class LocalModelHandler(BaseHTTPRequestHandler):
            """按照请求路径模拟主服务限流和备用模型响应。"""

            def do_POST(self):
                """记录模型请求，依次模拟限流、工具调用与最终回复。"""
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body, self.headers.get("Authorization")))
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
                """关闭本地模拟服务的常规访问日志。"""
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), LocalModelHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                with tempfile.TemporaryDirectory() as work:
                    model_file = Path(work) / "model.toml"
                    model_file.write_text(
                        "[model]\n"
                        'name = "file-model"\n'
                        f'base_url = "{base}/primary/v1"\n'
                        'api_key = "local-test-key"\n',
                        encoding="utf-8",
                    )
                    result = self.run_cli(
                        "--config",
                        str(model_file),
                        "chat",
                        "统计 hello",
                        config={
                            "KAMTEN_MODEL": "primary-model",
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
            [payload["model"] for _, payload, _ in requests],
            ["primary-model", "backup-model", "primary-model", "backup-model"],
        )
        self.assertEqual(requests[-1][1]["messages"][-1]["tool_call_id"], "count-1")
        self.assertEqual(
            [authorization for _, _, authorization in requests],
            ["Bearer local-test-key", None, "Bearer local-test-key", None],
        )

"""验证交付配置保留新能力的容器入口，并让 CI 覆盖前端和真实依赖。"""

import unittest
from pathlib import Path

# 项目根目录，供读取交付配置文件使用。
ROOT = Path(__file__).resolve().parents[1]

# 文档提供但早期容器配置没有透传的运行配置项。
RUNTIME_SETTINGS = (
    "KAMTEN_MODEL_TIMEOUT",
    "KAMTEN_MODEL_RETRIES",
    "KAMTEN_MODEL_COOLDOWN",
    "KAMTEN_NATIVE_VISION",
    "KAMTEN_FALLBACK_NATIVE_VISION",
    "KAMTEN_EMBED_MODEL",
    "KAMTEN_EMBED_BASE_URL",
    "KAMTEN_EMBED_API_KEY",
    "KAMTEN_VISION_MODEL",
    "KAMTEN_VISION_BASE_URL",
    "KAMTEN_VISION_API_KEY",
    "KAMTEN_IMAGE_MODEL",
    "KAMTEN_IMAGE_BASE_URL",
    "KAMTEN_IMAGE_API_KEY",
    "KAMTEN_PROACTIVE",
    "KAMTEN_FOLLOWUP_SECONDS",
    "KAMTEN_FOCUS_IDLE_SECONDS",
    "KAMTEN_FOCUS_ADB",
    "KAMTEN_FOCUS_EMULATOR",
    "KAMTEN_LOG_DIR",
    "KAMTEN_LOG_FILE",
    "KAMTEN_LOG_COLOR",
)


class DeliveryConfigTests(unittest.TestCase):
    """用不依赖 Docker 的静态检查防止发布配置再次落后。"""

    def test_compose_forwards_runtime_settings(self):
        """确认约定的模型、记忆、图像、角色、聚焦和日志配置都从宿主透传。"""
        text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        missing = [name for name in RUNTIME_SETTINGS if f"{name}:" not in text]
        self.assertEqual(missing, [])

    def test_ci_covers_frontend_and_real_dependencies(self):
        """确认持续集成不只跑离线 Python 用例，还构建前端并连接真实中间件。"""
        text = (ROOT / ".github" / "workflows" / "checks.yml").read_text(
            encoding="utf-8"
        )
        for fragment in (
            "frontend:",
            'node-version: "22"',
            "npm ci",
            "npm run build",
            "integration:",
            "pgvector/pgvector:pg16",
            "redis:7.4-alpine",
            "KAMTEN_TEST_DATABASE_URL",
            "KAMTEN_TEST_REDIS_URL",
        ):
            self.assertIn(fragment, text)

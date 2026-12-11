"""验证容器部署使用的存活与就绪探针。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import MemoryStore
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions


def build(health=None) -> WebPanel:
    """组装不带数据库依赖的探针测试工作台。"""
    store = MemoryStore()
    persona = Persona(PersonaOptions(), MemoryEnergyStore())
    conversation = build_conversation(None, max_rounds=4, timeout=10, store=store)
    jobs = ImageJobs(Archive(Path(tempfile.mkdtemp())), OfflineImageProvider())
    return WebPanel(
        WebHistory(None),
        store,
        conversation,
        persona,
        Vision(),
        offline=True,
        journal=None,
        search=None,
        jobs=jobs,
        health=health,
    )


class HealthTests(unittest.IsolatedAsyncioTestCase):
    """通过 HTTP 请求验证健康探针的退出语义。"""

    async def test_liveness_and_readiness_without_dependencies(self):
        """未配置外部服务时，两种探针都应可用。"""
        async with AsyncClient(
            transport=ASGITransport(app=create_app(build())),
            base_url="http://127.0.0.1",
        ) as client:
            self.assertEqual((await client.get("/livez")).json(), {"status": "alive"})
            ready = await client.get("/healthz")
            self.assertEqual(ready.status_code, 200)
            self.assertEqual(ready.json(), {"status": "ok"})

    async def test_failed_dependency_returns_unavailable_without_detail(self):
        """依赖检查失败时返回 503，且不把连接地址写进响应。"""

        async def broken() -> None:
            """模拟数据库不可达。"""
            raise OSError("postgresql://user:pass@example.test/db")

        async with AsyncClient(
            transport=ASGITransport(app=create_app(build(broken))),
            base_url="http://127.0.0.1",
        ) as client:
            ready = await client.get("/healthz")
            self.assertEqual(ready.status_code, 503)
            self.assertEqual(ready.json(), {"status": "unavailable"})
            self.assertNotIn("postgresql", ready.text)
            self.assertEqual((await client.get("/livez")).status_code, 200)

    async def test_dependency_timeout_is_unavailable(self):
        """依赖检查超时同样判定为未就绪。"""

        async def slow() -> None:
            """模拟迟迟不返回的数据库检查。"""
            import asyncio

            await asyncio.sleep(2)

        app = create_app(build(slow))
        with patch("kamten.channels.web.server.HEALTH_TIMEOUT", 0.05):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client:
                self.assertEqual((await client.get("/healthz")).status_code, 503)

    async def test_remote_host_still_rejected(self):
        """探针也要遵守本机访问限制。"""
        async with AsyncClient(
            transport=ASGITransport(app=create_app(build())),
            base_url="http://example.test",
        ) as client:
            self.assertEqual((await client.get("/healthz")).status_code, 403)

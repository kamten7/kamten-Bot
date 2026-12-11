"""验证独立 API 进程重启后探针、会话和调试轨迹仍然可读。"""

import asyncio
import os
import socket
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit

from httpx import AsyncClient, TransportError

from workshop_fixture import isolated_workshop

DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")
WRITE = {"X-Kamten-Request": "1"}


def isolated_url(url: str, schema: str) -> str:
    """把独立进程限定到本轮测试创建的 schema。"""
    parts = urlsplit(url)
    values = dict(parse_qsl(parts.query))
    values["search_path"] = schema + ",public"
    return parts._replace(query=urlencode(values)).geturl()


def free_port() -> int:
    """让系统分配一个尚未占用的本机端口。"""
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        return reserve.getsockname()[1]


@asynccontextmanager
async def process(env: dict, *args: str):
    """启动并回收本测试专用的 API 进程。"""
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-m",
        "kamten",
        *args,
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield child
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def until(fetch, matches, seconds: float = 15):
    """轮询跨进程状态，容忍服务启动期间的短暂断线。"""
    async with asyncio.timeout(seconds):
        while True:
            try:
                result = await fetch()
                if matches(result):
                    return result
            except TransportError:
                pass
            await asyncio.sleep(0.15)


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class DeploymentTests(unittest.IsolatedAsyncioTestCase):
    """模拟部署后的进程重启，确认探针和数据恢复。"""

    async def test_api_restart_preserves_thread_and_trace(self):
        """确认重启后健康探针、消息和调试轨迹来自同一个持久库。"""
        with tempfile.TemporaryDirectory(prefix="kamten-deploy-") as medium:
            async with isolated_workshop(DB) as pool:
                schema = await pool.fetchval("SELECT current_schema()")
                port = free_port()
                env = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("KAMTEN_")
                }
                env.update(
                    KAMTEN_DATABASE_URL=isolated_url(DB, schema),
                    KAMTEN_MEDIA_ROOT=medium,
                    KAMTEN_LOG_LEVEL="ERROR",
                    PYTHONUTF8="1",
                )
                async with AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", headers=WRITE, timeout=8
                ) as api:
                    async with process(env, "api", "--port", str(port)):
                        ready = await until(
                            lambda: api.get("/healthz"),
                            lambda item: item.status_code == 200,
                        )
                        self.assertEqual(ready.json(), {"status": "ok"})
                        thread = (await api.post("/api/threads")).json()
                        sent = await api.post(
                            f"/api/threads/{thread['id']}/messages",
                            data={
                                "text": "重启后仍要看到的轨迹",
                                "request_key": "restart",
                            },
                        )
                        self.assertEqual(sent.status_code, 200, sent.text)
                        before = (
                            await api.get(f"/api/debug/threads/{thread['id']}")
                        ).json()
                        message_ids = [item["id"] for item in before["messages"]]
                        turn_ids = [item["turn_id"] for item in before["turns"]]
                        self.assertEqual(len(before["messages"]), 2)
                        self.assertEqual(len(before["turns"]), 1)

                    async with process(env, "api", "--port", str(port)):
                        await until(
                            lambda: api.get("/healthz"),
                            lambda item: item.status_code == 200,
                        )
                        after = (
                            await api.get(f"/api/debug/threads/{thread['id']}")
                        ).json()
                        self.assertEqual(
                            [item["id"] for item in after["messages"]], message_ids
                        )
                        self.assertEqual(
                            [item["turn_id"] for item in after["turns"]], turn_ids
                        )
                        self.assertEqual(
                            (await api.get("/livez")).json(), {"status": "alive"}
                        )

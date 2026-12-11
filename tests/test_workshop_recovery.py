"""通过独立 FastAPI 和 worker 进程验证工坊中断恢复。"""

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
    """把独立进程的连接限定到本轮测试创建的 schema。"""
    parts = urlsplit(url)
    values = dict(parse_qsl(parts.query))
    values["search_path"] = schema + ",public"
    return parts._replace(query=urlencode(values)).geturl()


@asynccontextmanager
async def process(env: dict, *args: str):
    """启动并回收本测试专用的后端或 worker。"""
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
    """轮询跨进程状态，容忍本机服务启动的短暂断线。"""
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
class ProcessTests(unittest.IsolatedAsyncioTestCase):
    """测试真实进程重新连接后恢复同一轮工作和历史事件。"""

    async def test_api_and_worker_restart_preserve_report_and_events(self):
        """工坊经历 API 重启和执行器崩溃后仍只归档一次。"""
        with tempfile.TemporaryDirectory(prefix="kamten-workbench-") as medium:
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            async with isolated_workshop(DB) as pool:
                schema = await pool.fetchval("SELECT current_schema()")
                env = {
                    key: val
                    for key, val in os.environ.items()
                    if not key.startswith("KAMTEN_")
                }
                env.update(
                    KAMTEN_DATABASE_URL=isolated_url(DB, schema),
                    KAMTEN_MEDIA_ROOT=medium,
                    PYTHONUTF8="1",
                )
                async with AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", headers=WRITE, timeout=6
                ) as api:
                    async with process(env, "api", "--port", str(port)):
                        await until(
                            lambda: api.get("/api/state"), lambda item: item.is_success
                        )
                        thread = (await api.post("/api/threads")).json()
                        base = f"/api/threads/{thread['id']}"
                        path = base + "/workshop"
                        options = (await api.get(path)).json()["settings"]
                        options.update(enabled=True, demo_seconds=4, policy="buffer")
                        self.assertEqual(
                            (
                                await api.post(path + "/settings", json=options)
                            ).status_code,
                            200,
                        )
                        run = await api.post(
                            path + "/runs",
                            json={"key": "restart", "prompt": "保存工坊核对报告"},
                        )
                        self.assertEqual(run.status_code, 201, run.text)
                        run_id = run.json()["id"]
                        await api.post(path + "/social/fixtures/github")

                    async with process(env, "api", "--port", str(port)):
                        await until(
                            lambda: api.get("/api/state"), lambda item: item.is_success
                        )
                        self.assertFalse(
                            (await api.post(path + "/social/fixtures/github")).json()[
                                "inserted"
                            ]
                        )
                        cards = (await api.get(path + "/social")).json()["events"]
                        self.assertEqual(
                            [item["event_id"] for item in cards], ["demo-push-1"]
                        )

                        async def active():
                            """读取 API 返回的同一个受测工坊。"""
                            return (await api.get(path)).json()["runs"][0]

                        async with process(env, "worker", "--concurrency", "1"):
                            running = await until(
                                active, lambda item: item["task_state"] == "running"
                            )
                            task_id = running["task_id"]
                            first = await api.post(
                                base + "/messages",
                                data={"text": "你好", "request_key": "during"},
                            )
                            second = await api.post(
                                base + "/messages",
                                data={"text": "你好", "request_key": "during"},
                            )
                            self.assertEqual(first.status_code, 200, first.text)
                            self.assertEqual(
                                first.json()["reply"], second.json()["reply"]
                            )
                        # 只在隔离 schema 内推进测试租约，避免等待真实八秒。
                        await pool.execute(
                            "UPDATE kamten_tasks SET lease_until=now()-interval '1 second' WHERE id=$1",
                            task_id,
                        )
                        async with process(env, "worker", "--concurrency", "1"):
                            final = await until(
                                active, lambda item: item["state"] == "done", seconds=24
                            )
                        self.assertEqual(final["id"], run_id)
                        self.assertEqual(final["task_id"], task_id)
                        self.assertEqual(final["buffered"], 1)
                        archived = (await api.get(path + "/runs/" + run_id)).json()
                        phases = [item["phase"] for item in archived["trace"]]
                        self.assertEqual(phases.count("archived"), 1)
                        self.assertIn("保存工坊核对报告", archived["report"])
                        history = (await api.get(base)).json()["messages"]
                        self.assertEqual(len(history), 2)

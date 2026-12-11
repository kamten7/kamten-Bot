"""验证后台任务的进程恢复、会话隔离和持久化通知。"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import IncomingMessage, MemoryStore, new_id
from kamten.channels.qq.onebot import DeliveryUnknown, GatewayUnavailable
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.models.client import ModelMessage, ModelResult, ToolCall
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions
from kamten.storage.postgres import open_postgres
from kamten.tasks.notices import NoticeStore, Notifier
from kamten.tasks.store import TaskState, TaskStore

HEADERS = {"X-Kamten-Request": "1"}


async def wait_for(store: TaskStore, scope: str, key: str, state: TaskState):
    """等待数据库达到预计状态，并为测试设置总时限。"""
    async with asyncio.timeout(25):
        while True:
            found = await store.get(scope, key)
            if found and found.state == state:
                return found
            await asyncio.sleep(0.1)


class DelegatingProvider:
    """模拟模型明确委托，并在收到任务号后立即回复。"""

    # 模拟线路的日志名称。
    name = "task-fixture"

    async def complete(self, messages, tools=()):
        """根据最新消息模拟工具调用或普通聊天。"""
        message = messages[-1]
        if message.role == "tool":
            output = json.loads(message.content)
            return ModelResult(
                ModelMessage("assistant", "已入队 " + output["data"]["id"])
            )
        if message.content == "帮我交给后台":
            call = ToolCall("demo", "delegate_task", '{"text":"整理三条复习笔记"}')
            return ModelResult(ModelMessage("assistant", calls=(call,)))
        return ModelResult(ModelMessage("assistant", "仍然可以聊天"))


@unittest.skipUnless(
    os.getenv("KAMTEN_TEST_DATABASE_URL"), "需要本地 PostgreSQL 测试连接"
)
class TaskFlowTests(unittest.IsolatedAsyncioTestCase):
    """使用独立会话和临时进程执行端到端验证。"""

    async def _worker(self):
        """以独立进程启动实际 CLI，并清除测试无关的模型设置。"""
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("KAMTEN_")
        }
        env["KAMTEN_DATABASE_URL"] = os.environ["KAMTEN_TEST_DATABASE_URL"]
        env["PYTHONUTF8"] = "1"
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "kamten",
            "worker",
            "--concurrency",
            "2",
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _stop(self, process):
        """只结束本测试创建的 worker 进程。"""
        if process is not None and process.returncode is None:
            process.kill()
            await asyncio.wait_for(process.wait(), 5)

    async def test_process_crash_requeues_or_interrupts(self):
        """直接结束 worker，验证预算内重领、无预算终止和恢复轨迹。"""
        scope = "test:" + new_id()
        process = None
        async with open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool:
            store = TaskStore(pool)
            try:
                retry = await store.submit(
                    scope, "恢复联调", kind="demo", delay=3, max_attempts=2
                )
                once = await store.submit(
                    scope, "不再重领", kind="demo", delay=15, max_attempts=1
                )
                process = await self._worker()
                await wait_for(store, scope, retry.id, TaskState.RUNNING)
                await wait_for(store, scope, once.id, TaskState.RUNNING)
                await self._stop(process)
                process = await self._worker()
                completed = await wait_for(store, scope, retry.id, TaskState.DONE)
                await wait_for(store, scope, once.id, TaskState.INTERRUPTED)
                self.assertIn("恢复联调", completed.result)
                self.assertEqual(completed.attempts, 2)
                self.assertEqual(
                    [event["state"] for event in await store.events(scope, retry.id)],
                    ["queued", "running", "queued", "running", "done"],
                )
                self.assertTrue((await NoticeStore(store).pending(scope)))
            finally:
                await self._stop(process)
                await pool.execute("DELETE FROM kamten_tasks WHERE scope=$1", scope)

    async def test_notification_unknown_and_safe_retry(self):
        """模拟确认丢失、发送前断开和通知进程丢失。"""
        scope = "test:" + new_id()
        async with open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool:
            store = TaskStore(pool)
            notices = NoticeStore(store)
            sent = []

            async def send(task):
                """第一次明确没写入，第二次写入后丢失确认。"""
                sent.append(task.id)
                if len(sent) == 1:
                    raise GatewayUnavailable
                raise DeliveryUnknown("test-echo")

            try:
                first = await store.submit(scope, "发送测试")
                self.assertTrue(await store.cancel(scope, first.id))
                notifier = Notifier(notices, (scope,), send, lambda: True)
                self.assertTrue(await notifier.once())
                self.assertEqual(
                    (await notices.state(scope, first.id))["state"], "pending"
                )
                await pool.execute(
                    "UPDATE kamten_task_notices SET available_at=now() WHERE task_id=$1",
                    first.id,
                )
                self.assertTrue(await notifier.once())
                self.assertEqual(
                    await notices.state(scope, first.id),
                    {"state": "unknown", "attempts": 2, "echo": "test-echo"},
                )
                self.assertFalse(
                    await Notifier(
                        NoticeStore(store), (scope,), send, lambda: True
                    ).once()
                )
                self.assertEqual(sent, [first.id, first.id])

                second = await store.submit(scope, "发送进程退出")
                await store.cancel(scope, second.id)
                self.assertIsNotNone(await notices.claim((scope,)))
                await pool.execute(
                    "UPDATE kamten_task_notices SET lease_until=now()-interval '1 second' WHERE task_id=$1",
                    second.id,
                )
                self.assertIsNone(await NoticeStore(store).claim((scope,)))
                self.assertEqual(
                    (await notices.state(scope, second.id))["state"], "unknown"
                )
            finally:
                await pool.execute("DELETE FROM kamten_tasks WHERE scope=$1", scope)

    async def test_frontend_scope_and_model_delegation(self):
        """验证前台不等待执行，任务和通知仅能在其会话中访问。"""
        scope = "test:" + new_id()
        other = scope + ":other"
        with tempfile.TemporaryDirectory() as directory:
            async with open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool:
                tasks = TaskStore(pool)
                store = MemoryStore()
                persona = Persona(PersonaOptions(), MemoryEnergyStore())
                application = build_conversation(
                    DelegatingProvider(),
                    max_rounds=3,
                    timeout=10,
                    store=store,
                    tasks=tasks,
                )
                history = WebHistory(None)
                jobs = ImageJobs(Archive(Path(directory)), OfflineImageProvider())
                panel = WebPanel(
                    history,
                    store,
                    application,
                    persona,
                    Vision(),
                    offline=True,
                    journal=None,
                    search=None,
                    jobs=jobs,
                    tasks=tasks,
                )
                web_scope = None
                try:
                    delegated = await application.reply(
                        IncomingMessage(scope, "帮我交给后台")
                    )
                    (queued,) = await tasks.recent(scope)
                    self.assertIn(queued.id, delegated.message.text)
                    self.assertEqual(queued.state, TaskState.QUEUED)
                    regular = await application.reply(IncomingMessage(other, "继续聊"))
                    self.assertEqual(regular.message.text, "仍然可以聊天")
                    self.assertFalse(await tasks.recent(other))
                    async with AsyncClient(
                        transport=ASGITransport(
                            app=create_app(panel, serve_assets=False)
                        ),
                        base_url="http://127.0.0.1",
                    ) as client:
                        first = (
                            await client.post("/api/threads", headers=HEADERS)
                        ).json()
                        second = (
                            await client.post("/api/threads", headers=HEADERS)
                        ).json()
                        web_scope = "web:" + first["id"]
                        route = "/api/threads/" + first["id"]
                        other_route = "/api/threads/" + second["id"]
                        sent = await client.post(
                            route + "/tasks",
                            data={"text": "网页联调", "demo_seconds": "8"},
                            headers=HEADERS,
                        )
                        self.assertEqual(sent.status_code, 201)
                        task = sent.json()
                        self.assertEqual(
                            (
                                await client.get(other_route + "/tasks/" + task["id"])
                            ).status_code,
                            404,
                        )
                        cancelled = await client.post(
                            route + "/tasks/" + task["id"] + "/cancel", headers=HEADERS
                        )
                        self.assertEqual(cancelled.status_code, 200)
                        response = await client.get(route + "/task-notices")
                        self.assertEqual(
                            response.json(),
                            [{"id": task["id"], "state": "cancelled"}],
                        )
                        confirmed = await client.post(
                            route + "/task-notices/" + task["id"] + "/ack",
                            headers=HEADERS,
                        )
                        self.assertTrue((confirmed.json())["acknowledged"])
                        self.assertEqual(
                            (await client.get(route + "/task-notices")).json(), []
                        )
                finally:
                    await pool.execute(
                        "DELETE FROM kamten_tasks WHERE scope=ANY($1::text[])",
                        [value for value in (scope, web_scope) if value],
                    )

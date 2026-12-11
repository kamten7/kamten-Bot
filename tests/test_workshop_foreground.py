"""验证工坊和 Web 发言在三种策略下各自只处理一次。"""

import os
import tempfile
import unittest
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from kamten.application.bootstrap import build_conversation
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions
from kamten.storage.postgres import PostgresStore
from kamten.tasks.store import TaskState, TaskStore
from kamten.tasks.worker import TaskExecutor, Worker
from kamten.workshop.policy import Policy, Settings, Trigger
from kamten.workshop.runner import Runner
from kamten.workshop.store import Workshop
from workshop_fixture import isolated_workshop

DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")
WRITE = {"X-Kamten-Request": "1"}


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class ForegroundTests(unittest.IsolatedAsyncioTestCase):
    """通过 FastAPI 发送消息并观察隔离工作会话。"""

    async def test_message_dedup_and_each_policy(self):
        """继续、暂停和缓冲各自复用同一条前台消息，不重放历史。"""
        with tempfile.TemporaryDirectory() as work:
            async with isolated_workshop(DB) as pool:
                tasks, workshop = TaskStore(pool), Workshop(pool)
                runner = Runner(workshop, tasks)
                history, store = WebHistory(pool), PostgresStore(pool)
                panel = WebPanel(
                    history,
                    store,
                    build_conversation(None, max_rounds=3, timeout=5, store=store),
                    Persona(PersonaOptions(), MemoryEnergyStore()),
                    Vision(),
                    offline=True,
                    journal=None,
                    search=None,
                    jobs=ImageJobs(Archive(Path(work)), OfflineImageProvider()),
                    tasks=tasks,
                    runner=runner,
                )
                async with AsyncClient(
                    transport=ASGITransport(app=create_app(panel)),
                    base_url="http://127.0.0.1",
                ) as client:
                    for policy in Policy:
                        thread = await history.create()
                        await workshop.configure(
                            thread.scope,
                            Settings(enabled=True, policy=policy, demo_seconds=0),
                        )
                        run = await workshop.admit(thread.scope, Trigger.MANUAL, "once")
                        await runner.step(thread.scope)
                        previous = (await workshop.recent(thread.scope))[0]
                        data = {"text": "你好", "request_key": "repeat"}
                        route = "/api/threads/" + thread.id + "/messages"
                        first = await client.post(route, data=data, headers=WRITE)
                        second = await client.post(route, data=data, headers=WRITE)
                        self.assertEqual(first.status_code, 200, first.text)
                        self.assertEqual(first.json(), second.json())
                        self.assertEqual(len(await store.load(thread.scope)), 2)
                        different = await client.post(
                            route, data={**data, "text": "不同内容"}, headers=WRITE
                        )
                        self.assertEqual(different.status_code, 400)
                        after = (await workshop.recent(thread.scope))[0]
                        if policy is Policy.PAUSE:
                            self.assertEqual(after["state"], "paused")
                            old = await tasks.get(
                                "workshop:" + run["id"], previous["task_id"]
                            )
                            self.assertEqual(old.state, TaskState.CANCELLED)
                            await runner.step(thread.scope)
                            self.assertEqual(
                                (await workshop.recent(thread.scope))[0]["generation"],
                                2,
                            )
                        else:
                            self.assertEqual(after["task_id"], previous["task_id"])
                        task = await tasks.claim(8)
                        self.assertEqual(task.scope, "workshop:" + run["id"])
                        await Worker(tasks, TaskExecutor(None))._run_claimed(task)
                        await runner.step(thread.scope)
                        detail = await client.get(
                            "/api/threads/" + thread.id + "/workshop/runs/" + run["id"]
                        )
                        self.assertEqual(
                            detail.json()["buffered"], int(policy is Policy.BUFFER)
                        )
                        self.assertEqual(detail.json()["state"], "done")

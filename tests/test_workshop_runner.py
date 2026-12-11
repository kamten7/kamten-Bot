"""验证工坊复用任务恢复和持久报告，不领取用户的任务。"""

import os
import unittest

from kamten.tasks.store import TaskStore
from kamten.tasks.worker import TaskExecutor, Worker
from kamten.workshop.policy import Settings, Trigger
from kamten.workshop.runner import Runner
from kamten.workshop.store import Workshop
from workshop_fixture import isolated_workshop

DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class RunnerTests(unittest.IsolatedAsyncioTestCase):
    """验证工坊与既有 worker 的生命周期对接。"""

    async def test_recovered_task_and_report_are_not_duplicated(self):
        """任务进程中断后复用同一编号，归档和已读各发生一次。"""
        async with isolated_workshop(DB) as pool:
            workshop = Workshop(pool)
            tasks = TaskStore(pool)
            runner = Runner(workshop, tasks)
            await workshop.configure("web:test", Settings(enabled=True, demo_seconds=0))
            run = await workshop.admit(
                "web:test", Trigger.MANUAL, "once", "整理复习提纲"
            )
            await runner.step("web:test")
            crashed = await tasks.claim(8)
            self.assertEqual(crashed.kind, "workshop")
            await pool.execute(
                "UPDATE kamten_tasks SET lease_until=now()-interval '1 second' WHERE id=$1",
                crashed.id,
            )
            self.assertEqual(await tasks.recover(), 1)
            restarted = Runner(Workshop(pool), TaskStore(pool))
            await restarted.step("web:test")
            resumed = await tasks.claim(8)
            self.assertEqual(resumed.id, crashed.id)
            await Worker(tasks, TaskExecutor(None))._run_claimed(resumed)
            await restarted.step("web:test")
            await restarted.step("web:test")
            (archived,) = await workshop.recent("web:test")
            self.assertEqual(archived["state"], "done")
            self.assertIn("整理复习提纲", archived["report"])
            self.assertEqual(
                [item["phase"] for item in await runner.trace("web:test", run["id"])],
                ["planned", "delegated", "reviewed", "archived"],
            )
            self.assertFalse(await restarted.acknowledge("web:other", run["id"]))
            self.assertTrue(await restarted.acknowledge("web:test", run["id"]))
            self.assertIsNotNone((await workshop.recent("web:test"))[0]["read_at"])
            self.assertEqual(
                await pool.fetchval("SELECT count(*) FROM kamten_tasks"), 1
            )

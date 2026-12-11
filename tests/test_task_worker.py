"""验证独立执行器在真实 PostgreSQL 队列上的取消与时限。"""

import asyncio
import os
import unittest

from kamten.application.conversation import new_id
from kamten.storage.postgres import open_postgres
from kamten.tasks.store import TaskState, TaskStore
from kamten.tasks.worker import TaskExecutor, Worker


async def wait_for_state(store: TaskStore, scope: str, key: str, state: TaskState):
    """在有限时间内轮询一次真实数据库状态。"""
    async with asyncio.timeout(8):
        while True:
            job = await store.get(scope, key)
            if job.state == state:
                return job
            await asyncio.sleep(0.05)


@unittest.skipUnless(
    os.getenv("KAMTEN_TEST_DATABASE_URL"), "需要本地 PostgreSQL 测试连接"
)
class WorkerTests(unittest.IsolatedAsyncioTestCase):
    """在临时会话中验证后台运行行为。"""

    async def test_parallel_timeout_and_cancel(self):
        """验证并发两项任务，运行时取消且另一项到期。"""
        scope = "test:" + new_id()
        async with open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool:
            store = TaskStore(pool)
            timer = Worker(
                store, TaskExecutor(None), concurrency=2, heartbeat=0.1, lease=3
            )
            runner = asyncio.create_task(timer.run())
            try:
                first = await store.submit(scope, "慢任务", kind="demo", delay=10)
                second = await store.submit(
                    scope, "超时任务", kind="demo", delay=3, timeout=2
                )
                await wait_for_state(store, scope, first.id, TaskState.RUNNING)
                await wait_for_state(store, scope, second.id, TaskState.RUNNING)
                self.assertTrue(await store.cancel(scope, first.id))
                await wait_for_state(store, scope, second.id, TaskState.TIMEOUT)
                third = await store.submit(scope, "执行成功", kind="demo")
                output = await wait_for_state(store, scope, third.id, TaskState.DONE)
                self.assertIn("执行成功", output.result)
                self.assertIsNone((await store.get(scope, first.id)).result)
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                await pool.execute("DELETE FROM kamten_tasks WHERE scope=$1", scope)

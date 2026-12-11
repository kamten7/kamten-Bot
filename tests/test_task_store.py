"""在真实 PostgreSQL 上验证任务状态、归属和防重复规则。"""

import os
import unittest

from kamten.application.conversation import new_id
from kamten.storage.postgres import open_postgres
from kamten.tasks.store import TaskState, TaskStore


@unittest.skipUnless(
    os.getenv("KAMTEN_TEST_DATABASE_URL"), "需要本地 PostgreSQL 测试连接"
)
class TaskStoreTests(unittest.IsolatedAsyncioTestCase):
    """使用独立的临时会话验证执行租约。"""

    async def test_lifecycle_and_scope(self):
        """核对入队、领取、撤回、终态以及重复请求。"""
        scope = "test:" + new_id()
        async with open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool:
            store = TaskStore(pool)
            try:
                job = await store.submit(scope, "整理笔记", request_key="once")
                self.assertEqual(
                    job.id,
                    (await store.submit(scope, "整理笔记", request_key="once")).id,
                )
                self.assertIsNone(await store.get(scope + ":other", job.id))
                claimed = await store.claim(20)
                self.assertEqual(claimed.id, job.id)
                self.assertFalse(await store.cancel(scope + ":other", job.id))
                self.assertTrue(await store.cancel(scope, job.id))
                self.assertFalse(
                    await store.finish(claimed, TaskState.DONE, result="过期返回")
                )
                self.assertEqual(
                    [e["state"] for e in await store.events(scope, job.id)],
                    ["queued", "running", "cancelled"],
                )
                queued = await store.submit(scope, "排队取消")
                self.assertTrue(await store.cancel(scope, queued.id))
            finally:
                await pool.execute("DELETE FROM kamten_tasks WHERE scope=$1", scope)

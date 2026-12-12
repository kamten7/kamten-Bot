"""验证 PostgreSQL 日记、笔记、配额和主体隔离。"""

import os
import unittest
from datetime import timedelta

from kamten.application.conversation import Message, Role, new_id, utc_now
from kamten.memory.journal import Journal, JournalMemory
from kamten.storage.postgres import PostgresStore, open_postgres


@unittest.skipUnless(
    os.getenv("KAMTEN_TEST_DATABASE_URL"), "需要本地 PostgreSQL 测试连接"
)
class JournalTests(unittest.IsolatedAsyncioTestCase):
    """仅对每次测试创建的随机会话和主体执行数据库读写。"""

    async def test_diary_notes_and_forget(self):
        """验证按轮摘要、空闲摘要、笔记注入及主体隔离删除。"""
        scope = "web:" + new_id()
        subject = "test:" + new_id()
        other = subject + ":other"
        async with open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool:
            store = PostgresStore(pool)
            journal = Journal(pool)
            try:
                now = utc_now()
                messages = tuple(
                    Message(new_id(), Role.USER, f"面试准备 {i}", now) for i in range(4)
                )
                await store.append(scope, messages)
                self.assertTrue(await journal.summarize(scope, subject))
                self.assertFalse(await journal.summarize(scope, subject))
                await journal.add_note(scope, subject, "周五准备系统设计")
                await journal.add_note(scope, other, "另一个人的笔记")
                await store.append(
                    scope,
                    (
                        Message(
                            new_id(), Role.USER, "延时消息", now - timedelta(minutes=10)
                        ),
                    ),
                )
                self.assertTrue(
                    await journal.summarize(
                        scope, subject, idle_before=now - timedelta(minutes=5)
                    )
                )
                memo = await JournalMemory(journal).before_reply(scope, subject, "准备")
                self.assertIn("周五准备", memo)
                self.assertNotIn("另一个", memo)
                self.assertEqual(len(await journal.recent(subject)), 3)
                await journal.forget(scope, subject)
                self.assertFalse(await store.load(scope))
                self.assertFalse(await journal.recent(subject))
                self.assertIsNone(await journal.revision(subject))
                self.assertEqual(len(await journal.recent(other)), 1)
            finally:
                await journal.forget(scope, subject)
                await journal.forget(scope, other)

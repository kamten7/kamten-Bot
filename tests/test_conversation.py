"""验证会话服务的消息顺序、会话隔离和失败处理。"""

import asyncio
import unittest
from datetime import UTC, datetime

from kamten.application.conversation import (
    Conversation,
    IncomingMessage,
    MemoryStore,
    Role,
)


class RecordingModel:
    """记录收到的上下文，并返回固定回复。"""

    def __init__(self) -> None:
        """初始化用于检查模型输入的历史列表。"""
        self.turns = []

    async def respond(self, messages):
        """记录这轮输入，再让出执行机会以便并发任务运行。"""
        self.turns.append([message.text for message in messages])
        await asyncio.sleep(0)
        return "收到"


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    """覆盖会话服务的核心行为。"""

    async def test_concurrent_turns_preserve_order_and_session_isolation(self):
        """验证同会话保持顺序，其他会话使用独立历史。"""
        model = RecordingModel()
        store = MemoryStore()
        now = datetime(2026, 1, 1, tzinfo=UTC)
        ids = iter(str(number) for number in range(10))
        conv = Conversation(model, store, now=lambda: now, make_id=ids.__next__)

        first, second = await asyncio.gather(
            conv.reply(IncomingMessage("one", " 你好 ", "test")),
            conv.reply(IncomingMessage("one", "继续")),
        )
        await conv.reply(IncomingMessage("two", "另一个会话"))

        self.assertEqual(first.channel, "test")
        self.assertEqual(first.message.id, "1")
        self.assertEqual(second.message.created_at, now)
        self.assertEqual(
            model.turns, [["你好"], ["你好", "收到", "继续"], ["另一个会话"]]
        )
        self.assertEqual(
            [message.role for message in await store.load("one")],
            [Role.USER, Role.ASSISTANT, Role.USER, Role.ASSISTANT],
        )

    async def test_failed_model_call_does_not_append_partial_turn(self):
        """验证生成回复失败时不会留下半条会话记录。"""

        class FailingModel:
            """模拟生成回复失败的模型。"""

            async def respond(self, messages):
                """抛出固定异常以触发会话失败。"""
                raise RuntimeError("offline model failed")

        store = MemoryStore()
        conv = Conversation(FailingModel(), store)
        with self.assertRaises(RuntimeError):
            await conv.reply(IncomingMessage("one", "你好"))
        self.assertEqual(await store.load("one"), ())

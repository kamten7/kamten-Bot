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
    def __init__(self) -> None:
        self.turns = []

    async def respond(self, messages):
        self.turns.append([message.text for message in messages])
        await asyncio.sleep(0)
        return "收到"


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_turns_preserve_order_and_session_isolation(self):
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
        class FailingModel:
            async def respond(self, messages):
                raise RuntimeError("offline model failed")

        store = MemoryStore()
        conv = Conversation(FailingModel(), store)
        with self.assertRaises(RuntimeError):
            await conv.reply(IncomingMessage("one", "你好"))
        self.assertEqual(await store.load("one"), ())

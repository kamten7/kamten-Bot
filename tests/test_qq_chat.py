import tempfile
import unittest
from pathlib import Path

from kamten.application.conversation import Conversation, MemoryStore
from kamten.channels.qq.chat import QQChat, QQOutbound, QQPolicy
from kamten.channels.qq.onebot import (
    DeliveryUnknown,
    Event,
    GatewayUnavailable,
    Segment,
    Target,
)


class CapturingModel:
    async def respond(self, messages):
        return messages[-1].text


class CapturingGateway:
    def __init__(self):
        self.calls = []
        self.failures = []

    async def call(self, action, params):
        self.calls.append((action, params))
        if self.failures:
            raise self.failures.pop(0)
        return {}


def event(text, *, user=22, group=None, directed=False, number=1):
    parts = (Segment("text", {"text": text}),)
    if directed:
        parts = (Segment("at", {"qq": "11"}), *parts)
    return Event(11, Target(user, group), number, parts, 100)


class QQChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_whitelists_commands_pause_and_group_addressing(self):
        gateway = CapturingGateway()
        switches = []
        chat = QQChat(
            QQPolicy(11, frozenset({22}), frozenset({33}), frozenset({99})),
            Conversation(CapturingModel(), MemoryStore()),
            QQOutbound(gateway),
            switch_model=lambda: not switches.append(True),
        )
        await chat.handle((event("/pause"),))
        await chat.handle((event("blocked", user=55),))
        await chat.handle((event("群内闲聊", group=33),))
        self.assertEqual(gateway.calls, [])
        await chat.handle((event("/pause", user=99),))
        await chat.handle((event("暂停期间"),))
        await chat.handle((event("/model", group=33, user=99, directed=True),))
        await chat.handle((event("/model", user=99),))
        await chat.handle((event("/resume", user=99),))
        self.assertEqual(len(switches), 1)
        self.assertEqual(len(gateway.calls), 3)
        await chat.handle(
            (
                event("上文", group=33),
                event("你好", group=33, user=55, directed=True, number=2),
            )
        )
        action, payload = gateway.calls[-1]
        self.assertEqual(action, "send_group_msg")
        self.assertEqual(payload["message"][0]["data"]["id"], "2")
        self.assertEqual(
            payload["message"][1]["data"]["text"], "成员1：上文\n成员2：你好"
        )

    async def test_unknown_delivery_not_retried_and_records_echo(self):
        gateway = CapturingGateway()
        gateway.failures = [DeliveryUnknown("echo-demo")]
        outbound = QQOutbound(gateway)
        with self.assertRaises(DeliveryUnknown):
            await outbound.reply(event("hello"), "answer")
        self.assertEqual(len(gateway.calls), 1)
        self.assertEqual(
            list(outbound.unconfirmed), [("send_private_msg", "echo-demo")]
        )

    async def test_known_unsent_retries_and_only_first_chunk_quotes(self):
        gateway = CapturingGateway()
        gateway.failures = [GatewayUnavailable()]
        await QQOutbound(gateway).reply(event("hello"), "a" * 1002)
        self.assertEqual(len(gateway.calls), 3)
        self.assertEqual(gateway.calls[1][1]["message"][0]["type"], "reply")
        self.assertEqual(
            gateway.calls[2][1]["message"], [{"type": "text", "data": {"text": "aa"}}]
        )

    async def test_upload_stays_inside_root(self):
        with tempfile.TemporaryDirectory() as area:
            parent = Path(area)
            root = parent / "files"
            root.mkdir()
            (root / "inside.txt").touch()
            (parent / "outside.txt").touch()
            gateway = CapturingGateway()
            outbound = QQOutbound(gateway, file_root=root.resolve())
            with self.assertRaises(ValueError):
                await outbound.upload(Target(22), "../outside.txt")
            await outbound.upload(Target(22), "inside.txt")
            self.assertEqual(gateway.calls[0][0], "upload_private_file")

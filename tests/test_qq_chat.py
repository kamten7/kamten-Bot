"""验证 QQ 聊天权限、出站确认和允许发送的文件范围。"""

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
    """将本轮收到的文本原样返回，便于测试确认上下文。"""

    async def respond(self, messages):
        """回显最近一条用户消息。"""
        return messages[-1].text


class CapturingGateway:
    """记录出站动作，并可按预设顺序触发错误。"""

    def __init__(self):
        """初始化出站记录与待触发异常列表。"""
        self.calls = []
        self.failures = []

    async def call(self, action, params):
        """记录动作和参数，再返回结果或抛出下一项预设异常。"""
        self.calls.append((action, params))
        if self.failures:
            raise self.failures.pop(0)
        return {}


def event(text, *, user=22, group=None, directed=False, number=1):
    """构造带有指定会话、发送者和提及状态的 QQ 事件。"""
    parts = (Segment("text", {"text": text}),)
    if directed:
        parts = (Segment("at", {"qq": "11"}), *parts)
    return Event(11, Target(user, group), number, parts, 100)


class QQChatTests(unittest.IsolatedAsyncioTestCase):
    """覆盖接话规则和出站操作安全边界。"""

    async def test_whitelists_commands_pause_and_group_addressing(self):
        """验证用户授权、管理员命令、暂停和群聊提及规则。"""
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
        """验证投递结果未知时留存编号，且不再发送同一请求。"""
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
        """验证尚未发出的操作可以重试，长回复只有第一段带引用。"""
        gateway = CapturingGateway()
        gateway.failures = [GatewayUnavailable()]
        await QQOutbound(gateway).reply(event("hello"), "a" * 1002)
        self.assertEqual(len(gateway.calls), 3)
        self.assertEqual(gateway.calls[1][1]["message"][0]["type"], "reply")
        self.assertEqual(
            gateway.calls[2][1]["message"], [{"type": "text", "data": {"text": "aa"}}]
        )

    async def test_upload_stays_inside_root(self):
        """验证目录外的路径被拒绝，目录内文件可以发送。"""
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

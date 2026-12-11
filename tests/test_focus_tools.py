"""验证模型看到的聚焦工具在状态改变后立即收回。"""

import json
import unittest

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import IncomingMessage
from kamten.focus.modes import Focus, Mode
from kamten.models.client import ModelMessage, ModelResult, ToolCall


class SwitchingModel:
    """在返回首轮工具调用之前切换模式，模拟请求在途时的撤销。"""

    def __init__(self, focus: Focus) -> None:
        """保存要切换的会话状态和每轮请求记录。"""
        self._focus = focus
        self.requests = []

    async def complete(self, messages, tools=()):
        """首轮返回已失效的工具调用，次轮返回确认文本。"""
        self.requests.append((messages, {item["function"]["name"] for item in tools}))
        if len(self.requests) == 1:
            self._focus.enter("focus-test", Mode.BROWSER)
            return ModelResult(
                ModelMessage(
                    "assistant", calls=(ToolCall("stale", "focus_project", "{}"),)
                )
            )
        return ModelResult(ModelMessage("assistant", "操作已取消"))


class FocusToolTests(unittest.IsolatedAsyncioTestCase):
    """从真实会话工具循环验证模式切换的执行边界。"""

    async def test_previous_tool_call_is_rejected_after_switch(self):
        """已发出的工具请求不能使用后来签发的授权。"""
        focus = Focus()
        focus.enter("focus-test", Mode.CREATIVE)
        model = SwitchingModel(focus)
        chat = build_conversation(model, max_rounds=3, timeout=4, focus=focus)
        with focus.turn("focus-test"):
            reply = await chat.reply(IncomingMessage("focus-test", "查看项目"))
        self.assertEqual(reply.message.text, "操作已取消")
        self.assertIn("focus_project", model.requests[0][1])
        self.assertNotIn("focus_controls", model.requests[0][1])
        self.assertNotIn("focus_controls", model.requests[1][1])
        status = json.loads(model.requests[1][0][-1].content)["status"]
        self.assertEqual(status, "permission_denied")
        self.assertIn("focus_controls", focus.snapshot("focus-test")["tools"])

    async def test_all_modes_release_on_exit_or_timeout(self):
        """每种模式均可进入、记录操作并退出或空闲过期。"""
        now = [0.0]
        focus = Focus(2, clock=lambda: now[0])
        expected = {
            Mode.CREATIVE: "focus_project",
            Mode.BROWSER: "focus_controls",
            Mode.ANDROID: "focus_controls",
            Mode.CAMERA: "focus_frames",
        }
        for mode, tool in expected.items():
            with self.subTest(mode=mode):
                entered = focus.enter("scope", mode)
                self.assertIn(tool, entered["tools"])
                focus.require("scope", entered["token"], mode).record("测试操作")
                left = focus.exit("scope", entered["token"])
                self.assertEqual(left["previous"]["summary"], ("测试操作",))
                focus.enter("scope", mode)
                now[0] += 2
                self.assertEqual(
                    focus.snapshot("scope")["previous"]["reason"], "timeout"
                )

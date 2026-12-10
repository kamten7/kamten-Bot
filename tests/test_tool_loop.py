"""验证模型多轮调用工具时的顺序、权限和执行限制。"""

import asyncio
import json
import unittest
from datetime import UTC, datetime

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.conversation import Message, Role
from kamten.models.client import ModelError, ModelMessage, ModelResult, ToolCall

USER = (Message("user", Role.USER, "sensitive user text", datetime.now(UTC)),)


def ask(*calls):
    """构造发起一批工具调用的模拟模型消息。"""
    return ModelMessage("assistant", calls=tuple(ToolCall(*call) for call in calls))


class ScriptedModel:
    """按固定顺序输出模型消息，同时记录每轮输入。"""

    name = "scripted"

    def __init__(self, *messages):
        """准备模型回复序列和请求记录。"""
        self.messages = iter(messages)
        self.requests = []

    async def complete(self, messages, tools=()):
        """记录本轮输入与可用工具，再返回预设的下一条回复。"""
        self.requests.append((messages, tools))
        return ModelResult(next(self.messages))


def loop(model, **kwargs):
    """组装只允许调用字符统计工具的测试执行器。"""
    return ToolLoop(model, builtin_tools(), lambda: frozenset({"count_text"}), **kwargs)


class ToolLoopTests(unittest.IsolatedAsyncioTestCase):
    """覆盖正常回复、多轮工具处理和执行边界。"""

    async def test_no_tool_preserves_normal_answer(self):
        """验证普通对话无需经过多余的工具轮次。"""
        runner = ScriptedModel(ModelMessage("assistant", "你好"))
        self.assertEqual(await loop(runner).respond(USER), "你好")
        self.assertEqual(len(runner.requests), 1)

    async def test_two_tool_rounds_preserve_ids_and_recover_invalid_arguments(self):
        """验证工具调用编号、错误回传和后续修正保留正确顺序。"""
        runner = ScriptedModel(
            ask(("a", "count_text", "{}"), ("b", "current_time", "{}")),
            ask(("c", "count_text", '{"text":"你好"}')),
            ModelMessage("assistant", "两个字符"),
        )
        with self.assertLogs("kamten.agent.tool_loop", level="INFO") as log:
            self.assertEqual(await loop(runner, max_rounds=3).respond(USER), "两个字符")
        second_request = runner.requests[1][0]
        errors = [json.loads(item.content)["status"] for item in second_request[-2:]]
        self.assertEqual(errors, ["invalid_arguments", "permission_denied"])
        self.assertEqual(
            [item.tool_call_id for item in second_request[-2:]], ["a", "b"]
        )
        final_request, final_tools = runner.requests[2]
        self.assertEqual(final_request[-1].tool_call_id, "c")
        self.assertEqual(
            json.loads(final_request[-1].content)["data"], {"characters": 2}
        )
        self.assertEqual(final_tools, ())
        events = "\n".join(log.output)
        for fragment in ("round=2", "status=invalid_arguments", "stop=answered"):
            self.assertIn(fragment, events)
        self.assertNotIn("sensitive user text", events)

    async def test_round_and_batch_budgets(self):
        """验证轮次数、工具数量和重复调用编号限制。"""
        call = ("id", "count_text", '{"text":"a"}')
        for runner, settings, error in (
            (ScriptedModel(ask(call)), {"max_rounds": 1}, "round_budget"),
            (
                ScriptedModel(ask(call, ("next", *call[1:]))),
                {"max_calls": 1},
                "tool_budget",
            ),
            (ScriptedModel(ask(call, call)), {}, "duplicate_tool_call"),
        ):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ModelError, error):
                    await loop(runner, **settings).respond(USER)

    async def test_turn_timeout_and_external_cancellation(self):
        """验证总耗时超限与外部取消分别按预期处理。"""
        started = asyncio.Event()

        class Pending:
            """模拟一直等待的模型，用于观察超时和取消。"""

            async def complete(self, messages, tools=()):
                """通知测试模型已经开始调用，然后等待外部结束。"""
                started.set()
                await asyncio.Future()

        with self.assertRaisesRegex(ModelError, "turn_timeout"):
            await loop(Pending(), timeout=0.01).respond(USER)
        started.clear()
        task = asyncio.create_task(loop(Pending()).respond(USER))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

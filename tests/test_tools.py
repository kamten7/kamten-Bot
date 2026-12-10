"""验证工具的参数校验、调用权限和异常处理。"""

import asyncio
import unittest

from kamten.agent.tools import Tool, ToolRegistry, builtin_tools
from kamten.models.client import ToolCall


class ToolTests(unittest.IsolatedAsyncioTestCase):
    """覆盖注册工具的成功和失败执行路径。"""

    async def test_schema_permissions_and_invalid_arguments(self):
        """验证只暴露允许的工具，并拒绝非法参数和越权调用。"""
        registry = builtin_tools()
        allowed = frozenset({"count_text"})
        self.assertEqual(
            [entry["function"]["name"] for entry in registry.describe(allowed)],
            ["count_text"],
        )
        for arguments in (
            "[]",
            "{}",
            '{"text":7}',
            '{"text":"hi","extra":1}',
            '{"text":NaN}',
        ):
            with self.subTest(arguments=arguments):
                result = await registry.execute(
                    ToolCall("a", "count_text", arguments), allowed
                )
                self.assertEqual(result.status, "invalid_arguments")
        result = await registry.execute(
            ToolCall("a", "count_text", '{"text":"你好"}'), allowed
        )
        self.assertEqual(result.data, {"characters": 2})
        self.assertEqual(result.call_id, "a")
        self.assertEqual(
            (
                await registry.execute(ToolCall("b", "current_time", "{}"), allowed)
            ).status,
            "permission_denied",
        )
        self.assertEqual(
            (await registry.execute(ToolCall("c", "unknown", "{}"), allowed)).status,
            "unknown_tool",
        )

    async def test_timeout_exception_and_cancellation(self):
        """验证工具超时、执行异常和外部取消使用不同处理方式。"""
        started = asyncio.Event()

        async def pending(arguments):
            """用一个未完成的等待模拟耗时工具。"""
            started.set()
            await asyncio.Future()

        async def broken(arguments):
            """模拟含内部错误明细的工具失败，用于检查返回信息。"""
            raise RuntimeError("sensitive provider content")

        schema = {"type": "object"}
        registry = ToolRegistry(
            (
                Tool("timeout", "times out", schema, pending, timeout=0.01),
                Tool("broken", "raises", schema, broken),
                Tool("cancel", "waits", schema, pending),
            )
        )
        allowed = frozenset({"timeout", "broken", "cancel"})
        self.assertEqual(
            (await registry.execute(ToolCall("t", "timeout", "{}"), allowed)).status,
            "timeout",
        )
        failed = await registry.execute(ToolCall("b", "broken", "{}"), allowed)
        self.assertEqual(failed.status, "tool_failed")
        self.assertNotIn("sensitive", failed.content())

        started.clear()
        task = asyncio.create_task(
            registry.execute(ToolCall("c", "cancel", "{}"), allowed)
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

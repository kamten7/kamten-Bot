"""定义助手可调用的工具、参数校验及结构化结果。"""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from jsonschema import Draft202012Validator

from kamten.models.client import ToolCall

MAX_ARGUMENT_CHARS = 16_384
MAX_RESULT_CHARS = 16_384


@dataclass(frozen=True, slots=True)
class Tool:
    """声明模型可见的工具及其实际执行函数。"""

    # 模型调用工具时使用的名称。
    name: str
    # 供模型选择工具时阅读的用途说明。
    description: str
    # 工具参数须符合的 JSON Schema。
    parameters: dict[str, Any]
    # 接收已校验参数并返回数据的异步函数。
    handler: Callable[[dict[str, Any]], Awaitable[Any]]
    # 工具单次执行允许的最长时间，单位为秒。
    timeout: float = 3.0


@dataclass(frozen=True, slots=True)
class ToolResult:
    """表示单次工具调用的返回数据或失败状态。"""

    # 用于把结果关联回模型发起的调用。
    call_id: str
    # 调用结果状态，例如 ok、timeout 或 permission_denied。
    status: str
    # 成功时返回的数据。失败时通常为空。
    data: Any = None

    def content(self) -> str:
        """将执行结果编码为可回传给模型的标准 JSON 文本。"""
        return json.dumps(asdict(self), ensure_ascii=True, allow_nan=False)


def finite_constant(value: str) -> None:
    """拒绝 JSON 参数中的 NaN 或无穷大。"""
    raise ValueError("Invalid JSON constant")


class ToolRegistry:
    """按名称保存工具，并在执行前检查权限与参数。"""

    def __init__(self, tools: tuple[Tool, ...] = ()) -> None:
        """注册工具并校验名称、超时和参数结构。"""
        self._tools: dict[str, tuple[Tool, Draft202012Validator]] = {}
        for tool in tools:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tool.name):
                raise ValueError("工具名称格式无效")
            if tool.name in self._tools:
                raise ValueError("工具名称重复")
            if not math.isfinite(tool.timeout) or tool.timeout <= 0:
                raise ValueError("工具超时必须是有限正数")
            schema = deepcopy(tool.parameters)
            if schema.get("type") != "object":
                raise ValueError("工具参数必须声明为对象")
            Draft202012Validator.check_schema(schema)
            self._tools[tool.name] = (tool, Draft202012Validator(schema))

    def describe(self, allowed: frozenset[str]) -> tuple[dict, ...]:
        """返回允许访问的工具描述和参数约束，供模型选择。"""
        return tuple(
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": deepcopy(validator.schema),
                },
            }
            for name, (tool, validator) in self._tools.items()
            if name in allowed
        )

    async def execute(self, call: ToolCall, allowed: frozenset[str]) -> ToolResult:
        """检查调用权限和参数，执行工具并返回统一结果。

        未知工具、入参错误、执行超时和异常均由 status 区分。外部取消继续向上传递。
        """

        def result(status: str, data: Any = None) -> ToolResult:
            """保留原调用编号并构造对应的工具结果。"""
            return ToolResult(call.id, status, data)

        entry = self._tools.get(call.name)
        if entry is None:
            return result("unknown_tool")
        if call.name not in allowed:
            return result("permission_denied")
        tool, validator = entry
        if len(call.arguments) > MAX_ARGUMENT_CHARS:
            return result("invalid_arguments")
        try:
            arguments = json.loads(call.arguments, parse_constant=finite_constant)
            if not validator.is_valid(arguments):
                return result("invalid_arguments")
        except (ValueError, RecursionError):
            return result("invalid_arguments")

        try:
            async with asyncio.timeout(tool.timeout):
                data = await tool.handler(arguments)
            success = result("ok", data)
            if len(success.content()) > MAX_RESULT_CHARS:
                return result("result_too_large")
            return success
        except TimeoutError:
            return result("timeout")
        except Exception:
            return result("tool_failed")


def builtin_tools(*extra: Tool) -> ToolRegistry:
    """注册两项内置只读工具，可显式加入渠道工具。"""

    async def count_text(arguments: dict[str, Any]) -> dict[str, int]:
        """返回输入文本的 Unicode 码点数。"""
        return {"characters": len(arguments["text"])}

    async def current_time(arguments: dict[str, Any]) -> dict[str, str]:
        """返回精确到秒的 UTC 时间文本。"""
        return {"utc": datetime.now(UTC).isoformat(timespec="seconds")}

    return ToolRegistry(
        (
            Tool(
                "count_text",
                "统计一段文字的 Unicode 字符数",
                {
                    "type": "object",
                    "properties": {"text": {"type": "string", "maxLength": 4000}},
                    "required": ["text"],
                    "additionalProperties": False,
                },
                count_text,
            ),
            Tool(
                "current_time",
                "读取当前 UTC 时间",
                {"type": "object", "properties": {}, "additionalProperties": False},
                current_time,
            ),
            *extra,
        )
    )

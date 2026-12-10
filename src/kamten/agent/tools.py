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
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[Any]]
    timeout: float = 3.0


@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    status: str
    data: Any = None

    def content(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=True, allow_nan=False)


def finite_constant(value: str) -> None:
    raise ValueError("Invalid JSON constant")


class ToolRegistry:
    def __init__(self, tools: tuple[Tool, ...] = ()) -> None:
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
        def result(status: str, data: Any = None) -> ToolResult:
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


def builtin_tools() -> ToolRegistry:
    async def count_text(arguments: dict[str, Any]) -> dict[str, int]:
        return {"characters": len(arguments["text"])}

    async def current_time(arguments: dict[str, Any]) -> dict[str, str]:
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
        )
    )

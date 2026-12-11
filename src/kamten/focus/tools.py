"""向模型提供聚焦状态与用户可见的操作摘要。"""

from kamten.agent.tools import Tool
from kamten.focus.modes import Focus, FocusDenied

TOOL_NAMES = frozenset({"focus_status", "focus_context"})


def focus_tools(focus: Focus) -> tuple[Tool, ...]:
    """声明只读取当前授权状态的工具，不接收会话编号或授权编号。"""
    schema = {"type": "object", "properties": {}, "additionalProperties": False}

    async def status(_arguments: dict) -> dict:
        """读取本轮所属的模式和有效工具。"""
        run = focus.current()
        if run is None:
            raise FocusDenied("聚焦授权已失效")
        return {"mode": run.mode.value, "tools": sorted(TOOL_NAMES)}

    async def context(_arguments: dict) -> dict:
        """读取已经确认的操作摘要。"""
        run = focus.current()
        if run is None:
            raise FocusDenied("聚焦授权已失效")
        return {"mode": run.mode.value, "summary": tuple(run.notes)}

    return (
        Tool("focus_status", "查看本轮的聚焦模式和工具范围", schema, status),
        Tool("focus_context", "查看本次聚焦中已确认的操作摘要", schema, context),
    )

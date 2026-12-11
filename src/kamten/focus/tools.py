"""向模型提供聚焦状态与用户可见的操作摘要。"""

from kamten.agent.tools import Tool
from kamten.focus.demo import Demo
from kamten.focus.modes import MODE_TOOLS, Focus, FocusDenied, Mode


def focus_tools(focus: Focus) -> tuple[Tool, ...]:
    """声明只读取当前授权状态的工具，不接收会话编号或授权编号。"""
    schema = {"type": "object", "properties": {}, "additionalProperties": False}

    def current(*modes: Mode):
        """执行前复核本轮仍持有此工具适用的模式。"""
        run = focus.current()
        if run is None or (modes and run.mode not in modes):
            raise FocusDenied("聚焦授权已失效")
        return run

    async def status(_arguments: dict) -> dict:
        """读取本轮所属的模式和有效工具。"""
        run = current()
        return {"mode": run.mode.value, "tools": sorted(MODE_TOOLS[run.mode])}

    async def context(_arguments: dict) -> dict:
        """读取已经确认的操作摘要。"""
        run = current()
        return {"mode": run.mode.value, "summary": tuple(run.notes)}

    async def project(_arguments: dict) -> dict:
        """读取用户最近打开或创建的创作项目简要信息。"""
        return {"project": current(Mode.CREATIVE).data.get("project")}

    async def controls(_arguments: dict) -> dict:
        """读取固定演示控件及最近一次复核的状态。"""
        demo = current(Mode.BROWSER, Mode.ANDROID).data.get("demo")
        return (demo if demo is not None else Demo()).view()

    async def frames(_arguments: dict) -> dict:
        """读取多帧本地分析摘要，不访问设备或读取原始图像。"""
        return {"frames": current(Mode.CAMERA).data.get("frames")}

    return (
        Tool("focus_status", "查看本轮的聚焦模式和工具范围", schema, status),
        Tool("focus_context", "查看本次聚焦中已确认的操作摘要", schema, context),
        Tool("focus_project", "查看当前创作项目的简要记录", schema, project),
        Tool("focus_controls", "查看自建演示控件树和复核结果", schema, controls),
        Tool("focus_frames", "查看用户已提交的多帧分析摘要", schema, frames),
    )

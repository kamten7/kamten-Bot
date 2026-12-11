"""提供自建演示控件树、固定动作和宏回放接口。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from kamten.channels.web.creative import Ticket
from kamten.channels.web.routes import WebPanel, require_browser_write
from kamten.focus.android import AndroidBridge
from kamten.focus.demo import LABELS, Demo, Step, Transition
from kamten.focus.modes import FocusDenied, FocusRun, Mode


class ActionInput(BaseModel):
    """用户点击的固定演示动作。"""

    # 已知控件对应的动作编号。
    action: Step


class MacroStep(BaseModel):
    """回放时必须匹配的一次结构化动作。"""

    # 已知控件对应的动作编号。
    action: Step
    # 动作开始前预期观察的状态。
    before: Literal["ready", "selected", "done"]
    # 动作执行后预期复核的状态。
    after: Literal["ready", "selected", "done"]


class MacroInput(BaseModel):
    """一次有上限的本地演示宏。"""

    # 按先后次序执行和核对的步骤。
    steps: Annotated[list[MacroStep], Field(min_length=1, max_length=12)]


def demo_router(panel: WebPanel, android: AndroidBridge | None = None) -> APIRouter:
    """配置演示的访问范围，拒绝任意页面、设备或控件输入。"""
    router = APIRouter(prefix="/threads/{thread_id}/focus/demo")
    writes = [Depends(require_browser_write)]

    async def session(
        thread_id: str, token: str, *, touch: bool = True
    ) -> tuple[str, FocusRun]:
        """只允许当前会话在浏览器或 Android 演示中操作。"""
        thread = await panel._thread(thread_id)
        run = panel.focus.require(thread.scope, token, touch=touch)
        if run.mode not in {Mode.ANDROID, Mode.BROWSER}:
            raise FocusDenied("请先进入演示模式")
        return thread.scope, run

    def adapter(run: FocusRun) -> Demo:
        """按授权编号分配独立的演示状态。"""
        demo = run.data.get("demo")
        if demo is None:
            demo = run.data["demo"] = Demo()
        return demo

    def view(run: FocusRun, demo: Demo) -> dict:
        """标明控件树来自浏览器、离线夹具或真实模拟器。"""
        return {
            **demo.view(),
            "native": bool(run.data.get("native")),
            "connectable": run.mode == Mode.ANDROID and android is not None,
        }

    @router.post("/connect", dependencies=writes)
    async def connect(thread_id: str, x_kamten_focus: Ticket) -> dict:
        """在用户明确选择后连接自建 Android 演示应用。"""
        scope, run = await session(thread_id, x_kamten_focus)
        if android is None or run.mode != Mode.ANDROID:
            raise FocusDenied("本地后端尚未启用 Android 模拟器")
        demo = adapter(run)
        await android.connect(scope, x_kamten_focus, demo)
        panel.focus.require(scope, x_kamten_focus, Mode.ANDROID)
        run.data["native"] = True
        run.record("已连接 Android 演示应用")
        return view(run, demo)

    @router.get("")
    async def locate(thread_id: str, x_kamten_focus: Ticket) -> dict:
        """返回当前控件树。"""
        scope, run = await session(thread_id, x_kamten_focus)
        demo = adapter(run)
        if android is not None and run.data.get("native"):
            await android.observe(scope, x_kamten_focus, demo)
        return view(run, demo)

    @router.get("/screenshot")
    async def screenshot(thread_id: str, x_kamten_focus: Ticket) -> Response:
        """读取该模式的可视快照。"""
        scope, run = await session(thread_id, x_kamten_focus, touch=False)
        data = (
            await android.screenshot(scope, x_kamten_focus)
            if android is not None and run.data.get("native")
            else adapter(run).screenshot()
        )
        return Response(data, media_type="image/png")

    @router.post("/action", dependencies=writes)
    async def action(
        thread_id: str, x_kamten_focus: Ticket, payload: ActionInput
    ) -> dict:
        """执行一个受限控件动作。"""
        scope, run = await session(thread_id, x_kamten_focus)
        demo = adapter(run)
        try:
            if android is not None and run.data.get("native"):
                await android.perform(scope, x_kamten_focus, demo, payload.action)
            else:
                demo.perform(payload.action)
        except ValueError as exc:
            raise FocusDenied(str(exc)) from None
        run.record("演示 · " + LABELS[payload.action])
        return view(run, demo)

    @router.post("/replay", dependencies=writes)
    async def replay(
        thread_id: str, x_kamten_focus: Ticket, payload: MacroInput
    ) -> dict:
        """回放并复核已保存的宏，失败时保持演示原状。"""
        scope, run = await session(thread_id, x_kamten_focus)
        demo = adapter(run)
        macro = [
            Transition(step.action, step.before, step.after) for step in payload.steps
        ]
        try:
            if android is not None and run.data.get("native"):
                await android.replay(scope, x_kamten_focus, demo, macro)
            else:
                demo.replay(macro)
        except ValueError as exc:
            raise FocusDenied(str(exc)) from None
        run.record(f"回放并复核 {len(payload.steps)} 个步骤")
        return view(run, demo)

    return router

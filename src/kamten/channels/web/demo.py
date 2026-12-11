"""提供自建演示控件树、固定动作和宏回放接口。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from kamten.channels.web.creative import Ticket
from kamten.channels.web.routes import WebPanel, require_browser_write
from kamten.focus.demo import LABELS, Demo, Step, Transition
from kamten.focus.modes import FocusRun, Mode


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


def demo_router(panel: WebPanel) -> APIRouter:
    """配置演示的访问范围，拒绝任意页面、设备或控件输入。"""
    router = APIRouter(prefix="/threads/{thread_id}/focus/demo")
    writes = [Depends(require_browser_write)]

    async def session(thread_id: str, token: str, *, touch: bool = True) -> FocusRun:
        """检查当前线程的浏览器演示授权。"""
        thread = await panel._thread(thread_id)
        return panel.focus.require(thread.scope, token, Mode.BROWSER, touch=touch)

    def adapter(run: FocusRun) -> Demo:
        """按授权编号分配独立的演示状态。"""
        demo = run.data.get("demo")
        if demo is None:
            demo = run.data["demo"] = Demo()
        return demo

    @router.get("")
    async def locate(thread_id: str, x_kamten_focus: Ticket) -> dict:
        """返回当前控件树。"""
        run = await session(thread_id, x_kamten_focus)
        return adapter(run).view()

    @router.get("/screenshot")
    async def screenshot(thread_id: str, x_kamten_focus: Ticket) -> Response:
        """读取该模式的可视快照。"""
        run = await session(thread_id, x_kamten_focus, touch=False)
        return Response(adapter(run).screenshot(), media_type="image/png")

    @router.post("/action", dependencies=writes)
    async def action(
        thread_id: str, x_kamten_focus: Ticket, payload: ActionInput
    ) -> dict:
        """执行一个受限控件动作。"""
        run = await session(thread_id, x_kamten_focus)
        demo = adapter(run)
        demo.perform(payload.action)
        run.record("演示 · " + LABELS[payload.action])
        return demo.view()

    @router.post("/replay", dependencies=writes)
    async def replay(
        thread_id: str, x_kamten_focus: Ticket, payload: MacroInput
    ) -> dict:
        """回放并复核已保存的宏，失败时保持演示原状。"""
        run = await session(thread_id, x_kamten_focus)
        demo = adapter(run)
        demo.replay(
            [Transition(step.action, step.before, step.after) for step in payload.steps]
        )
        run.record(f"回放并复核 {len(payload.steps)} 个步骤")
        return demo.view()

    return router

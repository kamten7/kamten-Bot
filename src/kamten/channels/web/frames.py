"""接收已授权的多帧输入并生成不包含原图的本地摘要。"""

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Header, UploadFile
from pydantic import BaseModel, Field

from kamten.channels.web.creative import Ticket
from kamten.channels.web.routes import WebPanel, photo, require_browser_write
from kamten.focus.modes import FocusDenied, Mode


class Consent(BaseModel):
    """用户明确允许或撤销多帧输入。"""

    # 本次聚焦中是否允许上传帧。
    enabled: bool
    # 撤销指定的采集授权，防止迟到的撤销影响下一次授权。
    capture: Annotated[str, Field(max_length=64)] | None = None


def frame_router(panel: WebPanel) -> APIRouter:
    """注册相机许可与多帧上传接口。"""
    router = APIRouter(
        prefix="/threads/{thread_id}/focus/frames",
        dependencies=[Depends(require_browser_write)],
    )

    @router.post("/consent")
    async def consent(thread_id: str, x_kamten_focus: Ticket, choice: Consent) -> dict:
        """每次允许时签发新编号，撤销后拒绝旧编号。"""
        thread = await panel._thread(thread_id)
        run = panel.focus.require(thread.scope, x_kamten_focus, Mode.CAMERA)
        if (
            not choice.enabled
            and choice.capture
            and choice.capture != run.data.get("capture")
        ):
            return {"capture": None}
        run.data.pop("capture", None)
        run.data.pop("frames", None)
        ticket = uuid4().hex if choice.enabled else None
        if ticket:
            run.data["capture"] = ticket
        run.record("用户授权多帧输入" if ticket else "用户撤销多帧输入")
        return {"capture": ticket}

    @router.post("")
    async def frames(
        thread_id: str,
        x_kamten_focus: Ticket,
        capture: Annotated[str, Header(alias="X-Kamten-Capture", max_length=64)],
        images: Annotated[list[UploadFile], File(min_length=2, max_length=3)],
    ) -> dict:
        """校验两到三帧，只保留尺寸、格式和内容差异摘要。"""
        thread = await panel._thread(thread_id)
        run = panel.focus.require(thread.scope, x_kamten_focus, Mode.CAMERA)
        if run.data.get("capture") != capture:
            raise FocusDenied("请重新授权多帧输入")
        pictures = [await photo(image) for image in images]
        # 上传期间可能退出或撤销，写摘要前再次核对两级授权。
        run = panel.focus.require(thread.scope, x_kamten_focus, Mode.CAMERA)
        if run.data.get("capture") != capture:
            raise FocusDenied("多帧输入授权已撤销")
        output = {
            "frames": [
                {"width": image.size[0], "height": image.size[1], "format": image.kind}
                for image in pictures
            ],
            "distinct": len({image.digest for image in pictures}),
        }
        run.data["frames"] = output
        run.record(f"已处理 {len(pictures)} 帧，{output['distinct']} 帧内容不同")
        return output

    return router

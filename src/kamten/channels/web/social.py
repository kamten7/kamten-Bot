"""提供授权 GitHub 通知和 QQ 空间模拟发布的 Web 控制接口。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from kamten.channels.web.routes import WebPanel, require_browser_write
from kamten.workshop.events import Events
from kamten.workshop.publications import Publications


class WatchRequest(BaseModel):
    """要开始或停止轮询的仓库。"""

    # 本地授权清单中的 GitHub owner/repository 名称。
    repository: Annotated[str, Field(min_length=3, max_length=140)]


class EventRequest(BaseModel):
    """精确标识一张事件通知卡。"""

    # 归一化后的来源。
    source: Annotated[str, Field(max_length=32)]
    # 仓库或模拟账号。
    target: Annotated[str, Field(max_length=140)]
    # 对方平台提供的稳定编号。
    event_id: Annotated[str, Field(max_length=80)]


class DraftRequest(BaseModel):
    """保存一份等待显式确认的动态预览。"""

    # 同一次草稿操作可复用的请求编号。
    key: Annotated[str, Field(min_length=1, max_length=120)]
    # 由用户填写并核对的正文。
    body: Annotated[str, Field(min_length=1, max_length=1000)]
    # 将首个发送尝试标记为演示失败。
    simulate_failure: bool = False


def social_router(
    panel: WebPanel, events: Events, publications: Publications
) -> APIRouter:
    """向同一 Web 会话公开监控、模拟和发布控制。"""
    router = APIRouter(prefix="/threads/{thread_id}/workshop/social")
    writes = [Depends(require_browser_write)]

    async def scope_for(thread_id: str) -> str:
        """用现有会话目录核对数据归属。"""
        return (await panel._thread(thread_id)).scope

    @router.get("")
    async def overview(thread_id: str) -> dict:
        """展示通知、仓库配置和模拟发布状态。"""
        scope = await scope_for(thread_id)
        return {
            **await events.snapshot(scope),
            "publications": await publications.recent(scope),
        }

    @router.post("/watch", dependencies=writes)
    async def watch(thread_id: str, item: WatchRequest) -> dict:
        """启用对本地授权仓库的只读轮询。"""
        await events.watch(await scope_for(thread_id), item.repository)
        return {"watching": True}

    @router.post("/watch/remove", dependencies=writes)
    async def unwatch(thread_id: str, item: WatchRequest) -> dict:
        """取消后续轮询，原有通知保留。"""
        await events.unwatch(await scope_for(thread_id), item.repository)
        return {"watching": False}

    @router.post("/fixtures/{source}", dependencies=writes)
    async def replay(thread_id: str, source: Literal["github", "qzone"]) -> dict:
        """触发固定离线事件，用于验收通知去重。"""
        return {"inserted": await events.fixture(await scope_for(thread_id), source)}

    @router.post("/events/read", dependencies=writes)
    async def read(thread_id: str, item: EventRequest) -> dict:
        """确认已查看当前会话的一张通知卡。"""
        if not await events.read(
            await scope_for(thread_id), item.source, item.target, item.event_id
        ):
            raise HTTPException(404, "当前会话找不到事件")
        return {"read": True}

    @router.post("/drafts", dependencies=writes, status_code=201)
    async def draft(thread_id: str, item: DraftRequest) -> dict:
        """保存用户要预览的动态。"""
        return await publications.draft(
            await scope_for(thread_id), item.key, item.body, item.simulate_failure
        )

    @router.post("/publications/{key}/{action}", dependencies=writes)
    async def publication(
        thread_id: str, key: str, action: Literal["confirm", "retry", "cancel"]
    ) -> dict:
        """对已保存动态执行显式确认、重试或取消。"""
        if not await publications.change(await scope_for(thread_id), key, action):
            raise HTTPException(409, "当前会话的这条动态不能执行该操作")
        return {"updated": True}

    return router

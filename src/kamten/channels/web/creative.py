"""在创作聚焦模式中提供项目、角色素材和图像作业接口。"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field

from kamten.application.conversation import Role, new_id
from kamten.channels.web.routes import WebPanel, photo, require_browser_write
from kamten.focus.modes import FocusDenied, Mode
from kamten.focus.studio import Studio
from kamten.media.images import decode_picture, read_file

Ticket = Annotated[str, Header(alias="X-Kamten-Focus", max_length=64)]


class ProjectDraft(BaseModel):
    """创建一项可恢复的创作项目。"""

    # 界面显示的项目名。
    title: Annotated[str, Field(min_length=1, max_length=120)]
    # 可选的初始提示词。
    prompt: Annotated[str, Field(max_length=2000)] = ""


class RenderDraft(BaseModel):
    """提交当前项目的提示词及可选的角色素材。"""

    # 发送给图像作业的文字。
    prompt: Annotated[str, Field(min_length=1, max_length=2000)]
    # 当前项目中已存在的参考图编号。
    asset: Annotated[str, Field(max_length=64)] | None = None


def creative_router(panel: WebPanel, studio: Studio) -> APIRouter:
    """注册受创作模式限制的项目和图像接口。"""
    router = APIRouter(prefix="/threads/{thread_id}/focus/projects")
    writes = [Depends(require_browser_write)]

    async def scope_for(thread_id: str, ticket: str) -> str:
        """只接受当前会话持有的创作授权。"""
        thread = await panel._thread(thread_id)
        panel.focus.require(thread.scope, ticket, Mode.CREATIVE)
        return thread.scope

    async def find(scope: str, project_id: str) -> dict:
        """返回当前会话内的项目。"""
        found = await asyncio.to_thread(studio.get, scope, project_id)
        if found is None:
            raise HTTPException(404, "找不到当前会话的创作项目")
        return found

    @router.get("")
    async def projects(thread_id: str, x_kamten_focus: Ticket) -> list[dict]:
        """列出当前会话的项目。"""
        scope = await scope_for(thread_id, x_kamten_focus)
        return await asyncio.to_thread(studio.list_projects, scope)

    @router.post("", status_code=201, dependencies=writes)
    async def create(
        thread_id: str, draft: ProjectDraft, x_kamten_focus: Ticket
    ) -> dict:
        """创建创作项目。"""
        scope = await scope_for(thread_id, x_kamten_focus)
        result = await asyncio.to_thread(
            studio.create, scope, draft.title, draft.prompt
        )
        run = panel.focus.require(scope, x_kamten_focus, Mode.CREATIVE)
        run.data["project"] = {"id": result["id"], "title": result["title"]}
        run.record("创建项目 · " + result["title"])
        return result

    @router.get("/prompt")
    async def prompt(thread_id: str, x_kamten_focus: Ticket) -> dict:
        """从当前会话最近的用户消息提取一段可编辑的提示词。"""
        scope = await scope_for(thread_id, x_kamten_focus)
        messages = await panel.store.load(scope)
        latest = next(
            (item.text for item in reversed(messages) if item.role == Role.USER), ""
        )
        return {"prompt": latest.strip()[:2000]}

    @router.get("/{project_id}")
    async def project(thread_id: str, project_id: str, x_kamten_focus: Ticket) -> dict:
        """返回项目、角色素材和最近生成的图片。"""
        scope = await scope_for(thread_id, x_kamten_focus)
        result = await find(scope, project_id)
        result["assets"] = await asyncio.to_thread(studio.assets, scope, project_id)
        run = panel.focus.require(scope, x_kamten_focus, Mode.CREATIVE)
        run.data["project"] = {"id": result["id"], "title": result["title"]}
        if result["job_id"]:
            result["image_url"] = f"/api/threads/{thread_id}/images/{result['job_id']}"
        return result

    @router.post("/{project_id}/assets", status_code=201, dependencies=writes)
    async def asset(
        thread_id: str,
        project_id: str,
        x_kamten_focus: Ticket,
        label: Annotated[str, Form(max_length=120)],
        image: Annotated[UploadFile, File()],
    ) -> dict:
        """校验并保存一张角色素材。"""
        scope = await scope_for(thread_id, x_kamten_focus)
        await find(scope, project_id)
        picture = await photo(image)
        run = panel.focus.require(scope, x_kamten_focus, Mode.CREATIVE)
        item = await asyncio.to_thread(
            studio.add_asset, scope, project_id, label, picture
        )
        run.record("保存角色素材 · " + item["label"])
        return item

    @router.post("/{project_id}/render", status_code=201, dependencies=writes)
    async def render(
        thread_id: str, project_id: str, draft: RenderDraft, x_kamten_focus: Ticket
    ) -> dict:
        """复用图像作业，成功后登记项目结果。"""
        scope = await scope_for(thread_id, x_kamten_focus)
        await find(scope, project_id)
        picture = None
        if draft.asset:
            reference = await asyncio.to_thread(
                studio.reference, scope, project_id, draft.asset
            )
            if reference is None:
                raise HTTPException(404, "找不到当前项目的参考图")
            picture = await asyncio.to_thread(
                lambda: decode_picture(read_file(reference))
            )
        run = panel.focus.require(scope, x_kamten_focus, Mode.CREATIVE)
        if run.data.get("rendering"):
            raise FocusDenied("当前创作模式有一个作业正在执行")
        run.data["rendering"] = True
        try:
            job = await studio.jobs.run(scope, new_id(), draft.prompt, picture)
            if not job.output:
                raise HTTPException(502, "图片作业未成功完成")
            panel.focus.require(scope, x_kamten_focus, Mode.CREATIVE)
            await asyncio.to_thread(
                studio.update_result, scope, project_id, draft.prompt.strip(), job.id
            )
            run.record("已生成图像")
            return {"url": f"/api/threads/{thread_id}/images/{job.id}"}
        finally:
            run.data.pop("rendering", None)

    return router

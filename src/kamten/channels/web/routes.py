"""定义聊天、记忆、图片与任务的 FastAPI 路由。"""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel

from kamten.application.conversation import (
    Conversation,
    ConversationStore,
    IncomingMessage,
    Message,
    new_id,
)
from kamten.channels.web.history import WebHistory, WebThread
from kamten.focus.modes import Focus, Mode
from kamten.focus.studio import Studio
from kamten.media.images import IMAGE_BUDGET, MAX_BYTES, Picture, decode_picture
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.memory.journal import Journal
from kamten.memory.search import MemorySearch
from kamten.persona.energy import Persona
from kamten.tasks.notices import NoticeStore
from kamten.tasks.store import TaskStore
from kamten.workshop.foreground import Foreground
from kamten.workshop.runner import Runner

if TYPE_CHECKING:
    from kamten.channels.web.debug import DebugView


def message_payload(message: Message) -> dict:
    """将历史消息转换为不含内部路径和图片数据的浏览器响应。"""
    return {"id": message.id, "role": message.role.value, "text": message.text}


async def photo(upload: UploadFile) -> Picture:
    """读取有限字节并检查上传图片的实际格式。"""
    data = await upload.read(MAX_BYTES + 1)
    return await asyncio.to_thread(decode_picture, data)


async def require_browser_write(
    marker: Annotated[
        str | None, Header(alias="X-Kamten-Request", description="本机写请求固定填写 1")
    ] = None,
) -> None:
    """校验本机前端随写请求发送的标记。"""
    if marker != "1":
        raise HTTPException(403, "请从本机界面发起操作")


class EnterFocus(BaseModel):
    """由用户显式提交的模式选择。"""

    # 要进入的聚焦模式。
    mode: Mode


class FocusTicket(BaseModel):
    """需要匹配当前模式的操作标识。"""

    # 进入时签发的授权编号。
    token: str


class WebPanel:
    """复用现有助手服务实现本机浏览器入口。"""

    def __init__(
        self,
        history: WebHistory,
        store: ConversationStore,
        conversation: Conversation,
        persona: Persona,
        vision: Vision,
        *,
        offline: bool,
        journal: Journal | None,
        search: MemorySearch | None,
        jobs: ImageJobs,
        offline_images: bool = True,
        tasks: TaskStore | None = None,
        focus: Focus | None = None,
        studio: Studio | None = None,
        runner: Runner | None = None,
        debug: "DebugView | None" = None,
        health: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """绑定已有组件，浏览器仅访问自身的会话范围。

        health 是容器就绪探针使用的依赖检查，失败时由探针返回不可用。
        """
        self.history, self.store, self.conversation = history, store, conversation
        self.persona, self.vision = persona, vision
        self.offline, self.journal, self.search = offline, journal, search
        self.jobs = jobs
        self.offline_images = offline_images
        self.tasks = tasks
        self.focus = focus if focus is not None else Focus()
        self.studio = studio
        self.runner = runner
        self.debug = debug
        self.health = health
        self.foreground = Foreground(runner) if runner is not None else None

    def router(self) -> APIRouter:
        """注册公开路由，统一声明创建状态码与写请求校验。"""
        router = APIRouter(prefix="/api")
        write = [Depends(require_browser_write)]
        router.add_api_route("/state", self.state, methods=["GET"])
        router.add_api_route("/threads", self.threads, methods=["GET"])
        router.add_api_route(
            "/threads",
            self.create,
            methods=["POST"],
            dependencies=write,
            status_code=201,
        )
        router.add_api_route("/threads/{thread_id}", self.detail, methods=["GET"])
        router.add_api_route(
            "/threads/{thread_id}/messages",
            self.send,
            methods=["POST"],
            dependencies=write,
        )
        router.add_api_route(
            "/threads/{thread_id}/memory", self.memory, methods=["GET"]
        )
        router.add_api_route(
            "/threads/{thread_id}/memory",
            self.note,
            methods=["POST"],
            dependencies=write,
            status_code=201,
        )
        router.add_api_route(
            "/threads/{thread_id}/images",
            self.generate,
            methods=["POST"],
            dependencies=write,
            status_code=201,
        )
        router.add_api_route(
            "/threads/{thread_id}/images/{job_id}",
            self.image,
            methods=["GET"],
            response_class=FileResponse,
        )
        router.add_api_route(
            "/threads/{thread_id}/task-notices", self.pending_notices, methods=["GET"]
        )
        router.add_api_route(
            "/threads/{thread_id}/task-notices/{task_id}/ack",
            self.ack_notice,
            methods=["POST"],
            dependencies=write,
        )
        router.add_api_route(
            "/threads/{thread_id}/tasks", self.list_tasks, methods=["GET"]
        )
        router.add_api_route(
            "/threads/{thread_id}/tasks",
            self.submit_task,
            methods=["POST"],
            dependencies=write,
            status_code=201,
        )
        router.add_api_route(
            "/threads/{thread_id}/tasks/{task_id}", self.task_detail, methods=["GET"]
        )
        router.add_api_route(
            "/threads/{thread_id}/tasks/{task_id}/cancel",
            self.cancel_task,
            methods=["POST"],
            dependencies=write,
        )
        router.add_api_route(
            "/threads/{thread_id}/focus", self.focus_state, methods=["GET"]
        )
        router.add_api_route(
            "/threads/{thread_id}/focus",
            self.enter_focus,
            methods=["POST"],
            dependencies=write,
        )
        router.add_api_route(
            "/threads/{thread_id}/focus/exit",
            self.exit_focus,
            methods=["POST"],
            dependencies=write,
        )
        return router

    async def focus_state(self, thread_id: str) -> dict:
        """查看当前会话的聚焦状态。"""
        thread = await self._thread(thread_id)
        return self.focus.snapshot(thread.scope)

    async def enter_focus(self, thread_id: str, choice: EnterFocus) -> dict:
        """按用户请求激活当前会话的指定模式。"""
        thread = await self._thread(thread_id)
        return self.focus.enter(thread.scope, choice.mode)

    async def exit_focus(self, thread_id: str, ticket: FocusTicket) -> dict:
        """退出编号匹配的模式并释放临时上下文。"""
        thread = await self._thread(thread_id)
        return self.focus.exit(thread.scope, ticket.token)

    def _task_store(self) -> TaskStore:
        """要求当前网页启用 PostgreSQL 后台任务。"""
        if self.tasks is None:
            raise HTTPException(409, "请用本地数据库配置启动后台任务")
        return self.tasks

    async def pending_notices(self, thread_id: str) -> list[dict]:
        """显示重启后仍待查看的本会话任务结果。"""
        thread = await self._thread(thread_id)
        pending = await NoticeStore(self._task_store()).pending(thread.scope)
        return [{"id": job.id, "state": job.state.value} for job in pending]

    async def ack_notice(self, thread_id: str, task_id: str) -> dict:
        """确认当前会话已经查看该任务结果。"""
        thread = await self._thread(thread_id)
        result = await NoticeStore(self._task_store()).acknowledge(
            thread.scope, task_id
        )
        return {"acknowledged": result}

    async def list_tasks(self, thread_id: str) -> list[dict]:
        """列出当前 Web 会话最近的任务。"""
        thread = await self._thread(thread_id)
        jobs = await self._task_store().recent(thread.scope)
        return [task.public() for task in jobs]

    async def submit_task(
        self,
        thread_id: str,
        text: Annotated[str, Form(max_length=4000)],
        demo_seconds: Annotated[str, Form(max_length=3)] = "",
        request_key: Annotated[str, Form(max_length=160)] = "",
    ) -> dict:
        """只在已授权的当前会话提交任务。"""
        thread = await self._thread(thread_id)
        seconds = demo_seconds.strip()
        task = await self._task_store().submit(
            thread.scope,
            text.strip(),
            kind="demo" if seconds else "text",
            delay=int(seconds) if seconds else 0,
            request_key=request_key.strip() or None,
        )
        return task.public()

    async def task_detail(self, thread_id: str, task_id: str) -> dict:
        """返回同会话任务的产物和状态记录。"""
        thread = await self._thread(thread_id)
        store = self._task_store()
        task = await store.get(thread.scope, task_id)
        if task is None:
            raise HTTPException(404, "当前会话找不到任务")
        return {**task.public(), "events": await store.events(thread.scope, task.id)}

    async def cancel_task(self, thread_id: str, task_id: str) -> dict:
        """撤回当前会话尚未结束的任务。"""
        thread = await self._thread(thread_id)
        if not await self._task_store().cancel(thread.scope, task_id):
            raise HTTPException(409, "当前会话没有可取消的任务")
        return {"cancelled": True}

    def configuration(self) -> dict:
        """返回界面可显示的状态，连接地址和密钥只保留在服务端。"""
        return {
            "offline": self.offline,
            "persistent": self.journal is not None,
            "name": self.persona.options.name,
            "offlineImages": self.offline_images,
            "tasks": self.tasks is not None,
            "workshop": self.runner is not None,
            "debug": self.debug is not None,
        }

    async def state(self) -> dict:
        """返回工作台启动信息。"""
        return self.configuration()

    async def threads(self) -> list[dict]:
        """列出可用的 Web 会话。"""
        return [thread.payload() for thread in await self.history.recent()]

    async def create(self) -> dict:
        """新建一条独立对话。"""
        thread = await self.history.create()
        return thread.payload()

    async def _thread(self, thread_id: str) -> WebThread:
        """校验编号存在且由本机 Web 入口创建。"""
        thread = await self.history.get(thread_id)
        if thread is None:
            raise HTTPException(404, "找不到这条 Web 会话")
        return thread

    async def detail(self, thread_id: str) -> dict:
        """加载当前会话的历史和精力。"""
        thread = await self._thread(thread_id)
        messages = await self.store.load(thread.scope)
        return {
            "thread": thread.payload(),
            "messages": [message_payload(m) for m in messages],
            "energy": await self.persona.status(thread.scope),
        }

    async def send(
        self,
        thread_id: str,
        text: Annotated[str, Form(max_length=8000)] = "",
        images: Annotated[
            list[UploadFile] | None, File(max_length=IMAGE_BUDGET)
        ] = None,
        request_key: Annotated[str, Form(max_length=120)] = "",
    ) -> dict:
        """验证上传图片，调用共享会话服务，再返回本轮参考资料。"""
        thread = await self._thread(thread_id)
        text = text.strip()
        if not text and not images:
            raise ValueError
        pictures = tuple([await photo(upload) for upload in (images or ())])
        key = request_key.strip() or new_id()
        evidence = (text, tuple(picture.digest for picture in pictures))
        fingerprint = hashlib.sha256(repr(evidence).encode()).hexdigest()
        guard = (
            self.foreground.request(thread.scope, key, fingerprint)
            if self.foreground is not None
            else nullcontext()
        )
        async with guard as receipt:
            if receipt is not None and receipt.cached is not None:
                return receipt.cached
            references = ()
            if receipt is not None and receipt.recovered is not None:
                reply_message = receipt.recovered
            else:
                prepared = await self.vision.prepare(text, pictures)
                with self.focus.turn(thread.scope):
                    reply = await self.conversation.reply(
                        IncomingMessage(
                            thread.scope,
                            prepared,
                            "web",
                            images=pictures,
                            request_id=receipt.message_id
                            if receipt is not None
                            else None,
                        )
                    )
                reply_message = message_payload(reply.message)
                references = reply.references
            updated = await self.history.touch(thread, text)
            payload = {
                "thread": updated.payload(),
                "reply": reply_message,
                "references": references,
                "energy": await self.persona.status(thread.scope),
            }
            if self.foreground is not None and receipt is not None:
                await self.foreground.complete(thread.scope, key, receipt, payload)
            return payload

    async def memory(
        self, thread_id: str, q: Annotated[str, Query(max_length=500)] = ""
    ) -> list[dict]:
        """列出或搜索当前 Web 会话的笔记日记。"""
        thread = await self._thread(thread_id)
        if self.journal is None:
            raise HTTPException(409, "使用本地存储配置启动后，可在这里查看记忆")
        query = q.strip()
        items = (
            tuple(hit.item for hit in await self.search.search(thread.scope, query))
            if query
            else await self.journal.recent(thread.scope)
        )
        return [
            {"id": item.id, "kind": item.kind, "content": item.content}
            for item in items
        ]

    async def note(
        self, thread_id: str, text: Annotated[str, Form(max_length=600)]
    ) -> dict:
        """为当前会话增加一条长期笔记。"""
        thread = await self._thread(thread_id)
        if self.journal is None:
            raise HTTPException(409, "持久记忆尚未启用")
        await self.journal.add_note(thread.scope, text.strip())
        return {"saved": True}

    async def generate(
        self,
        thread_id: str,
        text: Annotated[str, Form(max_length=2000)],
        reference: Annotated[UploadFile | None, File()] = None,
    ) -> dict:
        """提交生成或参考图编辑请求。"""
        thread = await self._thread(thread_id)
        picture = await photo(reference) if reference is not None else None
        job = await self.jobs.run(thread.scope, new_id(), text.strip(), picture)
        if not job.output:
            raise HTTPException(502, "图片作业未成功完成")
        return {"url": f"/api/threads/{thread.id}/images/{job.id}"}

    async def image(self, thread_id: str, job_id: str) -> FileResponse:
        """仅返回当前会话中已完成的图片。"""
        thread = await self._thread(thread_id)
        job = await asyncio.to_thread(self.jobs.status, thread.scope, job_id)
        if not job or not job.output or not job.output.is_file():
            raise HTTPException(404, "找不到这张图片")
        return FileResponse(job.output, media_type="image/jpeg")

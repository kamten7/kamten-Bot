"""提供浏览器使用的本地会话、记忆和创作接口。"""

import asyncio
import logging
import re
from pathlib import Path

import asyncpg
from aiohttp import web
from aiohttp.web_request import FileField

from kamten.application.conversation import (
    Conversation,
    ConversationStore,
    IncomingMessage,
    Message,
    new_id,
)
from kamten.channels.web.history import WebHistory, WebThread
from kamten.media.images import IMAGE_BUDGET, MAX_BYTES, Picture, decode_picture
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.memory.journal import Journal
from kamten.memory.search import MemorySearch
from kamten.models.client import ModelError
from kamten.persona.energy import Persona
from kamten.tasks.notices import NoticeStore
from kamten.tasks.store import TaskStore

LOGGER = logging.getLogger(__name__)
ASSETS = Path(__file__).parent / "assets"
MAX_FORM = IMAGE_BUDGET * MAX_BYTES + 65536


def message_payload(message: Message) -> dict:
    """将历史消息转换为不含内部路径和图片数据的浏览器响应。"""
    return {"id": message.id, "role": message.role.value, "text": message.text}


def problem(reason: str, status: int) -> web.Response:
    """统一返回浏览器可显示的错误消息。"""
    return web.json_response({"error": reason}, status=status)


@web.middleware
async def browser_boundary(request: web.Request, handler) -> web.StreamResponse:
    """限制访问来源和写入方式，避免其他网站触发本机操作。"""
    host = request.host
    if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host):
        return problem("只允许本机浏览器访问", 403)
    origin = request.headers.get("Origin")
    if origin and origin != f"http://{host}":
        return problem("请求来源与本机界面不一致", 403)
    if request.method == "POST" and request.headers.get("X-Kamten-Request") != "1":
        return problem("请从本机界面发起操作", 403)
    try:
        response = await handler(request)
    except web.HTTPRequestEntityTooLarge:
        response = problem("上传内容超过大小限制", 413)
    except web.HTTPException as exc:
        response = problem(exc.reason, exc.status)
    except ModelError:
        response = problem("模型暂未成功回复，请稍后重试", 502)
    except ValueError:
        response = problem("输入无法处理，请检查文本、图片格式或大小", 400)
    except (
        OSError,
        TimeoutError,
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
    ) as exc:
        LOGGER.warning("网页操作暂不可用，错误类型为 %s", type(exc).__name__)
        response = problem("本机服务暂不可用，请检查配置后再试", 503)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    )
    return response


async def photo(field: object) -> Picture:
    """从表单文件读取有限字节并检查实际图片格式。"""
    if not isinstance(field, FileField):
        raise ValueError
    data = await asyncio.to_thread(field.file.read, MAX_BYTES + 1)
    return await asyncio.to_thread(decode_picture, data)


def text_field(value: object, limit: int) -> str:
    """校验表单文本及其长度。"""
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError
    return value.strip()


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
    ) -> None:
        """绑定已有组件，浏览器仅访问自身的会话范围。"""
        self.history, self.store, self.conversation = history, store, conversation
        self.persona, self.vision = persona, vision
        self.offline, self.journal, self.search = offline, journal, search
        self.jobs = jobs
        self.offline_images = offline_images
        self.tasks = tasks

    def application(self) -> web.Application:
        """注册页面资源和 JSON 接口。"""
        app = web.Application(client_max_size=MAX_FORM, middlewares=[browser_boundary])
        app.add_routes(
            [
                web.get("/", self.index),
                web.get("/assets/{name}", self.asset),
                web.get("/api/state", self.state),
                web.get("/api/threads", self.threads),
                web.post("/api/threads", self.create),
                web.get("/api/threads/{id}", self.detail),
                web.post("/api/threads/{id}/messages", self.send),
                web.get("/api/threads/{id}/memory", self.memory),
                web.post("/api/threads/{id}/memory", self.note),
                web.post("/api/threads/{id}/images", self.generate),
                web.get("/api/threads/{id}/images/{job}", self.image),
                web.get("/api/threads/{id}/task-notices", self.pending_notices),
                web.post("/api/threads/{id}/task-notices/{task}/ack", self.ack_notice),
                web.get("/api/threads/{id}/tasks", self.list_tasks),
                web.post("/api/threads/{id}/tasks", self.submit_task),
                web.get("/api/threads/{id}/tasks/{task}", self.task_detail),
                web.post("/api/threads/{id}/tasks/{task}/cancel", self.cancel_task),
            ]
        )
        return app

    def _task_store(self) -> TaskStore:
        """要求当前网页启用 PostgreSQL 后台任务。"""
        if self.tasks is None:
            raise web.HTTPConflict(reason="请用本地数据库配置启动后台任务")
        return self.tasks

    async def pending_notices(self, request: web.Request) -> web.Response:
        """显示重启后仍待查看的本会话任务结果。"""
        thread = await self._thread(request)
        pending = await NoticeStore(self._task_store()).pending(thread.scope)
        return web.json_response(
            [{"id": job.id, "state": job.state.value} for job in pending]
        )

    async def ack_notice(self, request: web.Request) -> web.Response:
        """确认当前会话已经查看该任务结果。"""
        thread = await self._thread(request)
        result = await NoticeStore(self._task_store()).acknowledge(
            thread.scope, request.match_info["task"]
        )
        return web.json_response({"acknowledged": result})

    async def list_tasks(self, request: web.Request) -> web.Response:
        """列出当前 Web 会话最近的任务。"""
        thread = await self._thread(request)
        jobs = await self._task_store().recent(thread.scope)
        return web.json_response([task.public() for task in jobs])

    async def submit_task(self, request: web.Request) -> web.Response:
        """只在已授权的当前会话提交任务。"""
        thread = await self._thread(request)
        form = await request.post()
        prompt = text_field(form.get("text"), 4000)
        seconds = text_field(form.get("demo_seconds", ""), 3)
        key = text_field(form.get("request_key", ""), 160) or None
        task = await self._task_store().submit(
            thread.scope,
            prompt,
            kind="demo" if seconds else "text",
            delay=int(seconds) if seconds else 0,
            request_key=key,
        )
        return web.json_response(task.public(), status=201)

    async def task_detail(self, request: web.Request) -> web.Response:
        """返回同会话任务的产物和状态记录。"""
        thread = await self._thread(request)
        store = self._task_store()
        task = await store.get(thread.scope, request.match_info["task"])
        if task is None:
            raise web.HTTPNotFound(reason="当前会话找不到任务")
        return web.json_response(
            {**task.public(), "events": await store.events(thread.scope, task.id)}
        )

    async def cancel_task(self, request: web.Request) -> web.Response:
        """撤回当前会话尚未结束的任务。"""
        thread = await self._thread(request)
        if not await self._task_store().cancel(
            thread.scope, request.match_info["task"]
        ):
            raise web.HTTPConflict(reason="当前会话没有可取消的任务")
        return web.json_response({"cancelled": True})

    async def index(self, request: web.Request) -> web.StreamResponse:
        """提供浏览器工作台主页。"""
        return web.FileResponse(ASSETS / "index.html")

    async def asset(self, request: web.Request) -> web.StreamResponse:
        """只发行工作台所需的两个静态资源。"""
        name = request.match_info["name"]
        if name not in {"app.js", "style.css"}:
            raise web.HTTPNotFound()
        return web.FileResponse(ASSETS / name)

    def configuration(self) -> dict:
        """返回界面可显示的状态，连接地址和密钥只保留在服务端。"""
        return {
            "offline": self.offline,
            "persistent": self.journal is not None,
            "name": self.persona.options.name,
            "offlineImages": self.offline_images,
            "tasks": self.tasks is not None,
        }

    async def state(self, request: web.Request) -> web.Response:
        """返回工作台启动信息。"""
        return web.json_response(self.configuration())

    async def threads(self, request: web.Request) -> web.Response:
        """列出可用的 Web 会话。"""
        return web.json_response(
            [thread.payload() for thread in await self.history.recent()]
        )

    async def create(self, request: web.Request) -> web.Response:
        """新建一条独立对话。"""
        thread = await self.history.create()
        return web.json_response(thread.payload(), status=201)

    async def _thread(self, request: web.Request) -> WebThread:
        """校验编号存在且由本机 Web 入口创建。"""
        thread = await self.history.get(request.match_info["id"])
        if thread is None:
            raise web.HTTPNotFound(reason="找不到这条 Web 会话")
        return thread

    async def detail(self, request: web.Request) -> web.Response:
        """加载当前会话的历史和精力。"""
        thread = await self._thread(request)
        messages = await self.store.load(thread.scope)
        return web.json_response(
            {
                "thread": thread.payload(),
                "messages": [message_payload(m) for m in messages],
                "energy": await self.persona.status(thread.scope),
            }
        )

    async def send(self, request: web.Request) -> web.Response:
        """验证上传图片，交给共享会话服务，并返回这一轮的真实参考资料。"""
        thread = await self._thread(request)
        form = await request.post()
        text = text_field(form.get("text", ""), 8000)
        fields = form.getall("images", [])
        if len(fields) > IMAGE_BUDGET or (not text and not fields):
            raise ValueError
        pictures = tuple([await photo(field) for field in fields])
        prepared = await self.vision.prepare(text, pictures)
        reply = await self.conversation.reply(
            IncomingMessage(thread.scope, prepared, "web", images=pictures)
        )
        updated = await self.history.touch(thread, text)
        return web.json_response(
            {
                "thread": updated.payload(),
                "reply": message_payload(reply.message),
                "references": reply.references,
                "energy": await self.persona.status(thread.scope),
            }
        )

    async def memory(self, request: web.Request) -> web.Response:
        """列出或搜索当前 Web 会话的笔记日记。"""
        thread = await self._thread(request)
        if self.journal is None:
            return problem("使用本地存储配置启动后，可在这里查看记忆", 409)
        query = text_field(request.query.get("q", ""), 500)
        items = (
            tuple(hit.item for hit in await self.search.search(thread.scope, query))
            if query
            else await self.journal.recent(thread.scope)
        )
        return web.json_response(
            [
                {"id": item.id, "kind": item.kind, "content": item.content}
                for item in items
            ]
        )

    async def note(self, request: web.Request) -> web.Response:
        """为当前会话增加一条长期笔记。"""
        thread = await self._thread(request)
        if self.journal is None:
            return problem("持久记忆尚未启用", 409)
        form = await request.post()
        await self.journal.add_note(thread.scope, text_field(form.get("text"), 600))
        return web.json_response({"saved": True}, status=201)

    async def generate(self, request: web.Request) -> web.Response:
        """提交生成或参考图编辑请求。"""
        thread = await self._thread(request)
        form = await request.post()
        prompt = text_field(form.get("text"), 2000)
        supplied = form.get("reference")
        reference = await photo(supplied) if supplied is not None else None
        job = await self.jobs.run(thread.scope, new_id(), prompt, reference)
        if not job.output:
            return problem("图片作业未成功完成", 502)
        return web.json_response(
            {"url": f"/api/threads/{thread.id}/images/{job.id}"}, status=201
        )

    async def image(self, request: web.Request) -> web.StreamResponse:
        """仅返回当前会话中已完成的图片。"""
        thread = await self._thread(request)
        job = await asyncio.to_thread(
            self.jobs.status, thread.scope, request.match_info["job"]
        )
        if not job or not job.output or not job.output.is_file():
            raise web.HTTPNotFound(reason="找不到这张图片")
        return web.FileResponse(job.output, headers={"Content-Type": "image/jpeg"})


async def serve(panel: WebPanel, port: int) -> None:
    """在本机回环地址启动界面，退出时清理监听连接。"""
    runner = web.AppRunner(panel.application(), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
        print(f"kamten-Bot 网页：http://127.0.0.1:{port}", flush=True)
        await asyncio.Future()
    finally:
        await runner.cleanup()

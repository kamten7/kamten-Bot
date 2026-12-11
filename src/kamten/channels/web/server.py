"""组装 FastAPI 应用、本机访问限制与 Uvicorn 服务。"""

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress

import asyncpg
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from uvicorn import Config, Server

from kamten.channels.web.creative import creative_router
from kamten.channels.web.demo import demo_router
from kamten.channels.web.frames import frame_router
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.social import social_router
from kamten.channels.web.workshop import workshop_router
from kamten.focus.android import AndroidBridge
from kamten.focus.modes import FocusDenied
from kamten.media.images import IMAGE_BUDGET, MAX_BYTES
from kamten.models.client import ModelError
from kamten.workshop.events import Events
from kamten.workshop.github import GitHub
from kamten.workshop.policy import AdmissionDenied
from kamten.workshop.publications import DemoPublisher, Publications
from kamten_ui import ROOT as WEB_ROOT

LOGGER = logging.getLogger(__name__)
MAX_FORM = IMAGE_BUDGET * MAX_BYTES + 65536
# 容器探针等待依赖检查的最长秒数。
HEALTH_TIMEOUT = 5.0
INVALID_INPUT = "输入无法处理，请检查文本、图片格式或大小"
CONTENT_POLICY = (
    "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"
)
DOCS_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def problem(
    reason: str, status: int, headers: dict[str, str] | None = None
) -> JSONResponse:
    """保留现有前端使用的统一错误格式。"""
    return JSONResponse({"error": reason}, status_code=status, headers=headers)


async def http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """将框架的 HTTP 错误转换为统一响应，保留协议要求的响应头。"""
    reason = exc.detail if isinstance(exc.detail, str) else "请求无法处理"
    if exc.status_code == 413:
        reason = "上传内容超过大小限制"
    return problem(reason, exc.status_code, exc.headers)


async def invalid_request(
    _request: Request, _exc: RequestValidationError
) -> JSONResponse:
    """只返回公开的校验提示，避免把请求字段内容回显给用户。"""
    return problem(INVALID_INPUT, 400)


async def browser_boundary(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """限制浏览器访问来源，并统一处理运行中的业务错误。"""
    host = request.headers.get("Host", "")
    if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host):
        return problem("只允许本机浏览器访问", 403)
    origin = request.headers.get("Origin")
    if origin and origin != f"http://{host}":
        return problem("请求来源与本机界面不一致", 403)
    try:
        response = await call_next(request)
    except ModelError:
        response = problem("模型暂未成功回复，请稍后重试", 502)
    except (FocusDenied, AdmissionDenied) as exc:
        response = problem(str(exc), 409)
    except ValueError:
        response = problem(INVALID_INPUT, 400)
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
        DOCS_POLICY if request.url.path == "/docs" else CONTENT_POLICY
    )
    return response


async def index() -> FileResponse:
    """为单进程运行方式提供工作台主页。"""
    return FileResponse(WEB_ROOT / "index.html")


async def asset(name: str) -> FileResponse:
    """只发行工作台需要的两项静态资源。"""
    if name not in {
        "app.js",
        "focus.js",
        "frames.js",
        "style.css",
        "workshop.js",
        "workshop-events.js",
        "debug.js",
    }:
        raise HTTPException(404)
    return FileResponse(WEB_ROOT / "assets" / name)


def create_app(panel: WebPanel, *, serve_assets: bool = False) -> FastAPI:
    """使用已装配的服务创建 FastAPI 应用，并按启动方式提供静态资源。"""

    async def livez() -> JSONResponse:
        """存活探针不依赖外部服务，只确认进程可以响应。"""
        return JSONResponse({"status": "alive"})

    async def healthz() -> JSONResponse:
        """就绪探针检查已配置的数据库和缓存，错误细节只写日志。"""
        try:
            if panel.health is not None:
                await asyncio.wait_for(panel.health(), HEALTH_TIMEOUT)
        except Exception as exc:
            LOGGER.warning("健康检查失败，错误类型为 %s", type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, 503)
        return JSONResponse({"status": "ok"})

    runner = panel.runner
    events = None
    publications = None
    if runner is not None:
        events = Events(
            runner,
            GitHub(
                os.getenv("KAMTEN_GITHUB_REPOS", ""),
                os.getenv("KAMTEN_GITHUB_TOKEN", ""),
            ),
        )
        publications = Publications(
            runner.pool, DemoPublisher(runner.pool), now=runner.workshop.now
        )

    async def expire() -> None:
        """在前端未轮询时也清理过期模式。"""
        while True:
            await asyncio.sleep(min(panel.focus.idle_seconds, 2))
            panel.focus.sweep()

    async def automate(action: Callable[[], Awaitable[None]]) -> None:
        """维护相互独立的持久调度循环，临时失败后重试。"""
        while True:
            try:
                await action()
            except (
                asyncpg.PostgresError,
                asyncpg.InterfaceError,
                OSError,
                TimeoutError,
            ) as exc:
                LOGGER.warning("工坊调度暂不可用，错误类型为 %s", type(exc).__name__)
            await asyncio.sleep(1)

    async def expire_debug() -> None:
        """按保留期清理轨迹与反馈，每小时检查一次。"""
        while True:
            try:
                if panel.debug is not None:
                    await panel.debug.purge()
            except (
                asyncpg.PostgresError,
                asyncpg.InterfaceError,
                OSError,
                TimeoutError,
            ) as exc:
                LOGGER.warning(
                    "调试轨迹清理暂不可用，错误类型为 %s", type(exc).__name__
                )
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """启动定期清理，并随 HTTP 服务退出。"""
        watchdog = asyncio.create_task(expire())
        schedules = []
        if panel.debug is not None:
            schedules.append(asyncio.create_task(expire_debug()))
        if runner is not None and events is not None and publications is not None:
            schedules.extend(
                asyncio.create_task(automate(action))
                for action in (
                    runner.tick,
                    events.poll_one,
                    events.dispatch,
                    publications.drain_one,
                )
            )
        try:
            yield
        finally:
            watchdog.cancel()
            for schedule in schedules:
                schedule.cancel()
            await asyncio.gather(*schedules, return_exceptions=True)
            with suppress(asyncio.CancelledError):
                await watchdog

    app = FastAPI(
        lifespan=lifespan,
        title="kamten-Bot API",
        max_body_size=MAX_FORM,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        redirect_slashes=False,
    )
    app.middleware("http")(browser_boundary)
    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_api_route("/livez", livez, methods=["GET"], include_in_schema=False)
    app.add_api_route("/healthz", healthz, methods=["GET"], include_in_schema=False)
    app.include_router(panel.router())
    if panel.debug is not None:
        app.include_router(panel.debug.router(), prefix="/api")
    if runner is not None and events is not None and publications is not None:
        app.include_router(workshop_router(panel, runner), prefix="/api")
        app.include_router(social_router(panel, events, publications), prefix="/api")
    adb = os.getenv("KAMTEN_FOCUS_ADB")
    android = (
        AndroidBridge(
            panel.focus, adb, os.getenv("KAMTEN_FOCUS_EMULATOR", "emulator-5554")
        )
        if adb
        else None
    )
    app.include_router(demo_router(panel, android), prefix="/api")
    app.include_router(frame_router(panel), prefix="/api")
    if panel.studio is not None:
        app.include_router(creative_router(panel, panel.studio), prefix="/api")
    if serve_assets:
        app.add_api_route("/", index, methods=["GET"], include_in_schema=False)
        app.add_api_route(
            "/assets/{name}", asset, methods=["GET"], include_in_schema=False
        )
    return app


async def serve(
    panel: WebPanel,
    port: int,
    *,
    host: str = "127.0.0.1",
    serve_assets: bool = True,
) -> None:
    """在应用服务所在的异步事件循环中运行本机 Uvicorn 服务。

    host 默认只监听回环地址；容器部署时可显式设置为 0.0.0.0。
    """
    config = Config(
        create_app(panel, serve_assets=serve_assets),
        host=host,
        port=port,
        log_level="info",
        access_log=False,
        proxy_headers=False,
        ws="none",
    )
    await Server(config).serve()

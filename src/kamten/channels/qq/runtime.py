"""校验 QQ 接入参数，维护连接和消息队列的运行状态。"""

import asyncio
import ipaddress
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidHandshake, InvalidStatus, WebSocketException

from kamten.application.conversation import Conversation
from kamten.channels.qq.media import QQMedia
from kamten.media.archive import Archive
from kamten.media.vision import configured_vision
from kamten.channels.qq.chat import QQChat, QQOutbound, QQPolicy
from kamten.channels.qq.onebot import Event, Gateway, numeric_id
from kamten.channels.qq.queue import ChatQueue
from kamten.persona.energy import Persona
from kamten.channels.qq.task_notice import build_task_notifier
from kamten.tasks.store import TaskStore

LOGGER = logging.getLogger(__name__)
SOCKET_LOG = logging.Logger("kamten.channels.qq.socket", level=logging.WARNING)


@dataclass(frozen=True, slots=True)
class QQSettings:
    """保存 QQ 连接、访问范围和文件发送目录。"""

    # OneBot 正向 WebSocket 服务地址。
    url: str = field(repr=False)
    # 握手时使用的鉴权令牌。网关未启用鉴权时可为空。
    token: str = field(repr=False)
    # 允许接入的机器人、私聊、群聊与管理员范围。
    policy: QQPolicy
    # 允许发送文件的根目录。未设置时关闭文件发送。
    file_root: Path | None = field(default=None, repr=False)


def check_url(value: str) -> None:
    """检查网关地址是否有效，并要求远程连接使用加密 WebSocket。"""
    try:
        url = urlsplit(value)
        if not url.hostname or url.scheme not in {"ws", "wss"} or url.port == 0:
            raise ValueError
        if (
            url.username is not None
            or url.query
            or url.fragment
            or any(c.isspace() for c in value)
        ):
            raise ValueError
    except ValueError:
        raise ValueError("KAMTEN_QQ_URL 必须是有效的 WebSocket 地址") from None
    if url.scheme == "ws" and url.hostname != "localhost":
        try:
            if not ipaddress.ip_address(url.hostname).is_loopback:
                raise ValueError
        except ValueError:
            raise ValueError("远程 OneBot 连接需要 wss") from None


def load_qq_settings(env: Mapping[str, str]) -> QQSettings:
    """从环境变量读取并校验 QQ 接入配置。"""

    def ids(name: str) -> frozenset[int]:
        """解析逗号分隔的账号或群号。未设置时返回空集合。"""
        raw = env.get(name, "").strip()
        if not raw:
            return frozenset()
        values = [numeric_id(item.strip()) for item in raw.split(",")]
        if None in values:
            raise ValueError(f"{name} 必须是逗号分隔的正整数")
        return frozenset(item for item in values if item is not None)

    url = env.get("KAMTEN_QQ_URL", "").strip()
    check_url(url)
    token = env.get("KAMTEN_QQ_TOKEN", "").strip()
    if any(c.isspace() for c in token):
        raise ValueError("KAMTEN_QQ_TOKEN 格式无效")
    bot_id = numeric_id(env.get("KAMTEN_QQ_SELF_ID", "").strip())
    if bot_id is None:
        raise ValueError("KAMTEN_QQ_SELF_ID 必须是机器人账号的正整数 ID")
    users = ids("KAMTEN_QQ_USERS")
    groups = ids("KAMTEN_QQ_GROUPS")
    admins = ids("KAMTEN_QQ_ADMINS")
    if not (users or groups or admins):
        raise ValueError("至少配置一个 QQ 用户、群或管理员白名单")

    root = None
    raw = env.get("KAMTEN_QQ_FILE_ROOT", "").strip()
    if raw:
        try:
            path = Path(raw)
            if not path.is_absolute():
                raise ValueError
            root = path.resolve(strict=True)
            if not root.is_dir():
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            raise ValueError("KAMTEN_QQ_FILE_ROOT 必须是可访问的绝对目录") from None
    return QQSettings(url, token, QQPolicy(bot_id, users, groups, admins), root)


class DirectConnection(connect):
    """使用配置指定的地址建立连接，并拒绝握手重定向。"""

    def process_redirect(self, exc: Exception) -> Exception:
        """保留原握手异常，阻止客户端将连接改到重定向地址。"""
        return exc


async def run_qq(
    settings: QQSettings,
    conversation: Conversation,
    *,
    switch_model: Callable[[], bool],
    debounce: float = 1.0,
    reconnect_delay: float = 1.0,
    persona: Persona | None = None,
    tasks: TaskStore | None = None,
) -> None:
    """连接网关并持续接收事件，遇到可恢复的连接故障时等待后重试。

    debounce 和 reconnect_delay 均以秒计。关闭服务时会一并停止消息队列。
    """
    gateway = Gateway()
    shared = os.environ.get("KAMTEN_QQ_MEDIA_ROOT", "").strip()
    output = os.environ.get("KAMTEN_MEDIA_ROOT", "").strip()
    media = QQMedia(
        gateway,
        Path(shared) if shared else None,
        configured_vision(os.environ),
        Archive(Path(output)) if output else None,
    )
    outlet = QQOutbound(gateway, file_root=settings.file_root)
    app = QQChat(
        settings.policy,
        conversation,
        outlet,
        switch_model=switch_model,
        persona=persona,
        tasks=tasks,
        media=media,
    )
    # 队列的生命周期跨越多次连接，重连时仍能识别本进程处理过的事件。
    queue = ChatQueue(app.handle, debounce=debounce)
    headers = {"Authorization": f"Bearer {settings.token}"} if settings.token else None

    def on_event(event: Event) -> None:
        """只将通过账号和会话范围检查的事件交给队列。"""
        if app.policy.accepts(event) and queue.submit(event):
            app.observe(event)

    dispatch = (
        asyncio.create_task(
            build_task_notifier(tasks, settings.policy, outlet, gateway, app).run()
        )
        if tasks is not None
        else None
    )
    delay = reconnect_delay
    clock = asyncio.get_running_loop().time
    try:
        while True:
            started = clock()
            try:
                async with DirectConnection(
                    settings.url,
                    additional_headers=headers,
                    proxy=None,
                    open_timeout=8,
                    close_timeout=2,
                    logger=SOCKET_LOG,
                ) as socket:
                    LOGGER.info("OneBot connected")
                    await gateway.serve(socket, on_event)
            except InvalidStatus as exc:
                status = exc.response.status_code
                if status not in {408, 429} and status < 500:
                    raise ValueError(f"OneBot 握手失败 (HTTP {status})") from None
                LOGGER.warning("OneBot handshake failed status=%s", status)
            except InvalidHandshake:
                raise ValueError("OneBot 握手无效") from None
            except (OSError, TimeoutError, WebSocketException) as exc:
                LOGGER.warning("OneBot disconnected error=%s", type(exc).__name__)

            if clock() - started >= 10:
                delay = reconnect_delay
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
    finally:
        if dispatch is not None:
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)
        await queue.close()
        await app.close()
        await media.close()

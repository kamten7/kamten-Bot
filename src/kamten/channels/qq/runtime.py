import asyncio
import ipaddress
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidHandshake, InvalidStatus, WebSocketException

from kamten.application.conversation import Conversation
from kamten.channels.qq.chat import QQChat, QQOutbound, QQPolicy
from kamten.channels.qq.onebot import Event, Gateway, numeric_id
from kamten.channels.qq.queue import ChatQueue

LOGGER = logging.getLogger(__name__)
SOCKET_LOG = logging.Logger("kamten.channels.qq.socket", level=logging.WARNING)


@dataclass(frozen=True, slots=True)
class QQSettings:
    url: str = field(repr=False)
    token: str = field(repr=False)
    policy: QQPolicy
    file_root: Path | None = field(default=None, repr=False)


def check_url(value: str) -> None:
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
    def ids(name: str) -> frozenset[int]:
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
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


async def run_qq(
    settings: QQSettings,
    conversation: Conversation,
    *,
    switch_model: Callable[[], bool],
    debounce: float = 1.0,
    reconnect_delay: float = 1.0,
) -> None:
    gateway = Gateway()
    app = QQChat(
        settings.policy,
        conversation,
        QQOutbound(gateway, file_root=settings.file_root),
        switch_model=switch_model,
    )
    queue = ChatQueue(app.handle, debounce=debounce)
    headers = {"Authorization": f"Bearer {settings.token}"} if settings.token else None

    def on_event(event: Event) -> None:
        if app.policy.accepts(event):
            queue.submit(event)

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
        await queue.close()

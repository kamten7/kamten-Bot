"""解析 OneBot 事件，并在同一连接上传递事件与操作结果。"""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from websockets.exceptions import ConnectionClosed

_CQ = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)((?:,[^\]]*)?)\]")


def numeric_id(value: object) -> int | None:
    """将账号或群号转换为正整数。格式无效时返回 None。"""
    if (
        type(value) is str
        and value.isascii()
        and value.isdecimal()
        and len(value) <= 19
    ):
        value = int(value)
    if type(value) is int and 0 < value < 2**63:
        return value
    return None


def read_message_id(value: object) -> int | None:
    """读取可以为负数或零的消息编号。无法解析时返回 None。"""
    if type(value) is str and len(value) <= 20:
        if re.fullmatch(r"-?[0-9]+", value):
            value = int(value)
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    return None


def unescape_cq(text: str, *, parameter: bool = False) -> str:
    """还原 CQ 文本的转义字符，并按需要还原参数中的逗号。"""
    if parameter:
        text = text.replace("&#44;", ",")
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


@dataclass(frozen=True, slots=True)
class Segment:
    """表示一段文本、图片、引用或其他 OneBot 消息内容。"""

    # OneBot 消息段类型，例如 text、image 或 reply。
    kind: str
    # 与该类型对应的内容或参数字典。
    data: dict

    def wire(self) -> dict:
        """返回发送动作使用的消息段字典。"""
        return {"type": self.kind, "data": self.data}


def read_segments(message: object) -> tuple[Segment, ...]:
    """从 OneBot 消息段数组或 CQ 文本中解析消息段，并保留它们的顺序。"""
    if isinstance(message, list):
        return tuple(
            Segment(item["type"], item["data"])
            for item in message
            if isinstance(item, dict)
            and isinstance(item.get("type"), str)
            and isinstance(item.get("data"), dict)
        )
    if not isinstance(message, str):
        return ()
    segments = []
    offset = 0
    for match in _CQ.finditer(message):
        if match.start() > offset:
            segments.append(
                Segment("text", {"text": unescape_cq(message[offset : match.start()])})
            )
        data = {}
        for field in match.group(2).split(",")[1:]:
            key, separator, value = field.partition("=")
            if separator:
                data[key] = unescape_cq(value, parameter=True)
        segments.append(Segment(match.group(1), data))
        offset = match.end()
    if offset < len(message):
        segments.append(Segment("text", {"text": unescape_cq(message[offset:])}))
    return tuple(segments)


@dataclass(frozen=True, slots=True)
class Target:
    """标识私聊用户或发起群消息的成员与所属群。"""

    # 私聊对方或发送群消息的成员账号。
    user_id: int
    # 群聊编号。为空时表示私聊。
    group_id: int | None = None


@dataclass(frozen=True, slots=True)
class Event:
    """保存可由会话管线消费的消息或戳一戳通知。"""

    # 接收到事件的机器人账号。
    bot_id: int
    # 发起事件的用户与群聊归属。
    target: Target
    # 网关分配的消息编号。通知没有消息编号。
    message_id: int | None
    # 归一化后的消息段。戳一戳通知的消息段为空。
    parts: tuple[Segment, ...]
    # 事件发生的 Unix 时间，单位为秒。缺失或无效时为零。
    timestamp: int
    # 事件类别。普通消息使用 message，戳一戳使用 poke。
    kind: str = "message"
    # 通知的去重标识。普通消息使用 message_id。
    notice_id: str | None = None

    @property
    def session(self) -> str:
        """生成包含机器人账号及私聊或群聊归属的会话标识。"""
        if self.target.group_id is not None:
            return f"qq:{self.bot_id}:group:{self.target.group_id}"
        return f"qq:{self.bot_id}:private:{self.target.user_id}"

    @property
    def text(self) -> str:
        """按原顺序合并文本消息段并去掉首尾空白。"""
        return "".join(
            part.data["text"]
            for part in self.parts
            if part.kind == "text" and isinstance(part.data.get("text"), str)
        ).strip()

    @property
    def directed(self) -> bool:
        """判断事件是否来自私聊，或群消息是否明确提及机器人。"""
        return self.target.group_id is None or any(
            part.kind == "at" and numeric_id(part.data.get("qq")) == self.bot_id
            for part in self.parts
        )


def read_event(frame: dict) -> Event | None:
    """归一化入站消息与戳一戳通知，忽略不支持的事件和机器人自身消息。"""
    bot = numeric_id(frame.get("self_id"))
    user = numeric_id(frame.get("user_id"))
    if bot is None or user is None or bot == user:
        return None
    group = numeric_id(frame.get("group_id"))
    timestamp = frame.get("time", 0)
    if type(timestamp) is not int or timestamp < 0:
        timestamp = 0

    post = frame.get("post_type")
    if post == "message":
        scope = frame.get("message_type")
        if scope not in ("group", "private") or (scope == "group" and group is None):
            return None
        message_id = read_message_id(frame.get("message_id"))
        if message_id is None:
            return None
        target = Target(user, group if scope == "group" else None)
        return Event(
            bot, target, message_id, read_segments(frame.get("message")), timestamp
        )
    if (
        post == "notice"
        and frame.get("notice_type") == "notify"
        and frame.get("sub_type") == "poke"
    ):
        if numeric_id(frame.get("target_id")) != bot:
            return None
        return Event(
            bot, Target(user, group), None, (), timestamp, "poke", f"{user}:{timestamp}"
        )
    return None


class Socket(Protocol):
    """声明网关依赖的 WebSocket 基本读写方式。"""

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        """按收到的顺序异步读取文本或字节消息。"""
        ...

    async def send(self, message: str) -> None:
        """向当前连接写入一条文本消息。"""
        ...


class GatewayUnavailable(Exception):
    """表示没有可用连接，且本次操作尚未写入消息。"""


class DeliveryUnknown(Exception):
    """表示操作可能已执行，但网关未提供明确结果。"""

    def __init__(self, echo: str) -> None:
        """保存用于核对本次请求与响应的编号 echo。"""
        self.echo = echo
        super().__init__(f"OneBot delivery unconfirmed: {echo}")


class ActionRejected(Exception):
    """表示网关明确拒绝了本次操作。"""

    def __init__(self, code: int | None) -> None:
        """保存网关返回的操作结果码 code。"""
        self.code = code
        super().__init__(f"OneBot action rejected: {code}")


class Gateway:
    """管理当前网关连接，按请求编号分别交付回复和入站事件。"""

    def __init__(self, *, timeout: float = 8) -> None:
        """设置请求超时并初始化等待响应的请求表。timeout 以秒计。"""
        self._socket: Socket | None = None
        self._responses: dict[str, asyncio.Future[dict | None]] = {}
        self._timeout = timeout

    @property
    def connected(self) -> bool:
        """返回当前是否有正在读取的网关连接。"""
        return self._socket is not None

    async def serve(self, socket: Socket, on_event: Callable[[Event], None]) -> None:
        """持续读消息，将操作结果交给对应请求，并把事件传给 on_event。

        连接关闭时，唤醒仍在等待的请求以便报告结果未知。
        """
        if self._socket is not None:
            raise RuntimeError("OneBot reader already active")
        self._socket = socket
        try:
            async for raw in socket:
                try:
                    frame = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(frame, dict):
                    continue
                # 操作响应和聊天事件共用连接，先按 echo 匹配等待结果的请求。
                echo = frame.get("echo")
                if isinstance(echo, str) and "retcode" in frame:
                    response = self._responses.get(echo)
                    if response is not None and not response.done():
                        response.set_result(frame)
                    continue
                event = read_event(frame)
                if event is not None:
                    on_event(event)
        finally:
            self._socket = None
            for response in self._responses.values():
                if not response.done():
                    response.set_result(None)

    async def call(self, action: str, params: dict) -> dict:
        """发送 OneBot 操作并等待确认，成功时返回操作数据。

        无连接时抛出 GatewayUnavailable。请求超时、断线或收到延后确认时抛出 DeliveryUnknown。
        """
        socket = self._socket
        if socket is None:
            raise GatewayUnavailable
        echo = uuid4().hex
        frame = json.dumps({"action": action, "params": params, "echo": echo})
        response = asyncio.get_running_loop().create_future()
        self._responses[echo] = response
        try:
            try:
                async with asyncio.timeout(self._timeout):
                    await socket.send(frame)
                    result = await response
            except (TimeoutError, OSError, ConnectionClosed) as exc:
                raise DeliveryUnknown(echo) from exc
            if result is None:
                raise DeliveryUnknown(echo)
            code = result.get("retcode")
            status = result.get("status")
            if type(code) is not int or status not in ("ok", "failed"):
                raise DeliveryUnknown(echo)
            if code != 0 or status != "ok":
                raise ActionRejected(code)
            data = result.get("data")
            return data if isinstance(data, dict) else {}
        finally:
            self._responses.pop(echo, None)

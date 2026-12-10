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
    if type(value) is str and len(value) <= 20:
        if re.fullmatch(r"-?[0-9]+", value):
            value = int(value)
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    return None


def unescape_cq(text: str, *, parameter: bool = False) -> str:
    if parameter:
        text = text.replace("&#44;", ",")
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


@dataclass(frozen=True, slots=True)
class Segment:
    kind: str
    data: dict

    def wire(self) -> dict:
        return {"type": self.kind, "data": self.data}


def read_segments(message: object) -> tuple[Segment, ...]:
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
    user_id: int
    group_id: int | None = None


@dataclass(frozen=True, slots=True)
class Event:
    bot_id: int
    target: Target
    message_id: int | None
    parts: tuple[Segment, ...]
    timestamp: int
    kind: str = "message"
    notice_id: str | None = None

    @property
    def session(self) -> str:
        if self.target.group_id is not None:
            return f"qq:{self.bot_id}:group:{self.target.group_id}"
        return f"qq:{self.bot_id}:private:{self.target.user_id}"

    @property
    def text(self) -> str:
        return "".join(
            part.data["text"]
            for part in self.parts
            if part.kind == "text" and isinstance(part.data.get("text"), str)
        ).strip()

    @property
    def directed(self) -> bool:
        return self.target.group_id is None or any(
            part.kind == "at" and numeric_id(part.data.get("qq")) == self.bot_id
            for part in self.parts
        )


def read_event(frame: dict) -> Event | None:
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
    def __aiter__(self) -> AsyncIterator[str | bytes]: ...

    async def send(self, message: str) -> None: ...


class GatewayUnavailable(Exception):
    """No frame was written."""


class DeliveryUnknown(Exception):
    def __init__(self, echo: str) -> None:
        self.echo = echo
        super().__init__(f"OneBot delivery unconfirmed: {echo}")


class ActionRejected(Exception):
    def __init__(self, code: int | None) -> None:
        self.code = code
        super().__init__(f"OneBot action rejected: {code}")


class Gateway:
    def __init__(self, *, timeout: float = 8) -> None:
        self._socket: Socket | None = None
        self._responses: dict[str, asyncio.Future[dict | None]] = {}
        self._timeout = timeout

    async def serve(self, socket: Socket, on_event: Callable[[Event], None]) -> None:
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

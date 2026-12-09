import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import uuid4


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    session_id: str
    text: str
    channel: str = "cli"


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    role: Role
    text: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Reply:
    session_id: str
    channel: str
    message: Message


class ConversationModel(Protocol):
    async def respond(self, messages: tuple[Message, ...]) -> str: ...


class ConversationStore(Protocol):
    async def load(self, session_id: str) -> tuple[Message, ...]: ...

    async def append(self, session_id: str, messages: tuple[Message, ...]) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self._sessions: dict[str, tuple[Message, ...]] = {}

    async def load(self, session_id: str) -> tuple[Message, ...]:
        return self._sessions.get(session_id, ())

    async def append(self, session_id: str, messages: tuple[Message, ...]) -> None:
        self._sessions[session_id] = self._sessions.get(session_id, ()) + messages


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid4().hex


class Conversation:
    def __init__(
        self,
        model: ConversationModel,
        store: ConversationStore,
        *,
        now: Callable[[], datetime] = utc_now,
        make_id: Callable[[], str] = new_id,
    ) -> None:
        self._model = model
        self._store = store
        self._now = now
        self._make_id = make_id
        self._locks: dict[str, asyncio.Lock] = {}

    def _message(self, role: Role, text: str) -> Message:
        return Message(self._make_id(), role, text, self._now())

    async def reply(self, incoming: IncomingMessage) -> Reply:
        text = incoming.text.strip()
        if not text:
            raise ValueError("消息内容不能为空")
        if not incoming.session_id.strip():
            raise ValueError("会话 ID 不能为空")

        lock = self._locks.setdefault(incoming.session_id, asyncio.Lock())
        async with lock:
            history = await self._store.load(incoming.session_id)
            user = self._message(Role.USER, text)
            answer = await self._model.respond((*history, user))
            if not answer.strip():
                raise ValueError("模型返回了空回复")
            assistant = self._message(Role.ASSISTANT, answer)
            await self._store.append(incoming.session_id, (user, assistant))
        return Reply(incoming.session_id, incoming.channel, assistant)

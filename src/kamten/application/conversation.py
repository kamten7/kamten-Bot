"""定义跨渠道的会话数据与异步回复流程。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from contextvars import ContextVar
from enum import StrEnum
from time import monotonic
from typing import Protocol
from uuid import uuid4

from kamten.identity.person import subject_for
from kamten.media.images import Picture
from kamten.observability.logging import bind_turn, reset_turn
from kamten.observability.trace import (
    TraceRecorder,
    end_trace,
    record_event,
    start_trace,
)

LOGGER = logging.getLogger(__name__)


# 通过程序提供当前会话和消息编号，模型参数无法选择其他会话。
active_task_turn: ContextVar[tuple[str, str] | None] = ContextVar(
    "active_task_turn", default=None
)


class Role(StrEnum):
    """区分历史消息来自用户还是助手。"""

    # 用户发送的内容。
    USER = "user"
    # 助手生成的回复。
    ASSISTANT = "assistant"
    # 临时提供给模型的上下文说明，不写入会话历史。
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    """将各渠道的入站文本表示为同一种会话请求。"""

    # 渠道用于隔离历史的会话标识。
    session_id: str
    # 用户提交的原始文本。
    text: str
    # 接收消息的渠道名称，例如 cli 或 qq。
    channel: str = "cli"
    # 表示这条群消息是否触发了助手主动参与。
    proactive: bool = False
    # 当前请求的图片预览，只参与本轮处理。
    images: tuple[Picture, ...] = field(default=(), repr=False)
    # 已登记的入站请求编号；重试时关联同一对持久消息。
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class Message:
    """保存会话中一条已编号的消息。"""

    # 消息在应用内部的唯一标识。
    id: str
    # 消息发送者在会话中的角色。
    role: Role
    # 当前消息的文本内容。
    text: str
    # 创建消息的时刻，默认使用 UTC。
    created_at: datetime
    # 临时用于图片推理，持久历史只存文本。
    images: tuple[Picture, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class Reply:
    """携带出站渠道、会话和助手消息。"""

    # 这条回复所属的会话标识。
    session_id: str
    # 负责发送回复的渠道名称。
    channel: str
    # 助手生成的消息，包含正文、编号和创建时刻。
    message: Message
    # 实际提供给模型的本轮记忆摘录。
    references: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryContext:
    """同时提供模型提示和界面可展示的事实摘录。"""

    # 送入模型的记忆提示，空字符串表示无记忆。
    prompt: str = ""
    # 该提示包含的具体摘录。
    references: tuple[str, ...] = ()


class ConversationModel(Protocol):
    """约定会话服务如何请求模型生成文本。"""

    async def respond(self, messages: tuple[Message, ...]) -> str:
        """根据按时间顺序排列的历史和当前用户消息生成回复。"""
        ...


class ConversationStore(Protocol):
    """约定会话历史的读取和写入方式。"""

    async def load(self, session_id: str) -> tuple[Message, ...]:
        """按写入顺序读取指定会话的历史。"""
        ...

    async def append(self, session_id: str, messages: tuple[Message, ...]) -> None:
        """按给定顺序追加消息。"""
        ...


class ConversationMemory(Protocol):
    """定义对话读取记忆与完成一轮后的处理接口。"""

    async def prepare(self, scope: str, subject: str, text: str) -> MemoryContext:
        """返回本轮可供参考的记忆提示与摘录。

        scope 是本次会话，subject 是记忆所属的主体；两者分开后换一个入口仍然
        记得对方，但摘要范围仍按会话计算。
        """
        ...

    async def after_reply(self, scope: str, subject: str) -> None:
        """在消息写入后更新该主体的记忆。"""
        ...


class ConversationPersona(Protocol):
    """约定角色如何提供表达提示并记录消耗的精力。"""

    async def hint(self, subject: str) -> str:
        """返回主体当前适用的角色与表达提示。"""
        ...

    async def replied(self, subject: str, proactive: bool) -> None:
        """记录本轮已回复及其是否属于主动参与。"""
        ...


class MemoryStore:
    """将历史保存在当前进程中，供各会话独立读取。"""

    def __init__(self) -> None:
        """为不同会话初始化独立的历史记录。"""
        self._sessions: dict[str, tuple[Message, ...]] = {}

    async def load(self, session_id: str) -> tuple[Message, ...]:
        """返回指定会话的消息，首次读取时返回空元组。"""
        return self._sessions.get(session_id, ())

    async def append(self, session_id: str, messages: tuple[Message, ...]) -> None:
        """将一批消息按顺序追加到该会话。"""
        self._sessions[session_id] = self._sessions.get(session_id, ()) + messages


def utc_now() -> datetime:
    """返回带时区信息的当前 UTC 时间。"""
    return datetime.now(UTC)


def new_id() -> str:
    """生成用于标识消息的随机字符串。"""
    return uuid4().hex


class Conversation:
    """串行处理同一会话中的消息，同时允许不同会话独立执行。"""

    def __init__(
        self,
        model: ConversationModel,
        store: ConversationStore,
        *,
        memory: ConversationMemory | None = None,
        persona: ConversationPersona | None = None,
        now: Callable[[], datetime] = utc_now,
        make_id: Callable[[], str] = new_id,
        trace: TraceRecorder | None = None,
    ) -> None:
        """绑定模型和历史存储，允许测试注入固定时钟和编号来源。"""
        self._model = model
        self._memory = memory
        self._persona = persona
        self._store = store
        self._now = now
        self._make_id = make_id
        self._trace = trace
        self._locks: dict[str, asyncio.Lock] = {}

    def _message(self, role: Role, text: str) -> Message:
        """按指定角色生成一条带编号和时刻的消息。"""
        return Message(self._make_id(), role, text, self._now())

    async def _generate(
        self,
        messages: tuple[Message, ...],
        on_delta: Callable[[str], Awaitable[None]] | None,
    ) -> str:
        """请求一轮回复，支持流式时把每段正文立即交给调用方。

        模型没有 stream 方法或调用方不需要增量时，退回一次性返回完整文本，各渠道
        因此可以共用同一套会话逻辑。
        """
        stream = getattr(self._model, "stream", None)
        if on_delta is None or stream is None:
            return await self._model.respond(messages)
        parts: list[str] = []
        async for chunk in stream(messages):
            parts.append(chunk)
            await on_delta(chunk)
        return "".join(parts)

    async def reply(
        self,
        incoming: IncomingMessage,
        *,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> Reply:
        """生成回复，并在模型成功后把用户消息与助手回复一并写入历史。

        incoming 指定会话、渠道和文本。会话为空或模型返回空文本时抛出 ValueError。
        on_delta 不为空且模型支持流式时，每段正文到达就回调一次，回调抛出的异常会
        中断本轮；落库内容始终以完整回复为准。
        """
        text = incoming.text.strip()
        if not text:
            raise ValueError("消息内容不能为空")
        if not incoming.session_id.strip():
            raise ValueError("会话 ID 不能为空")

        # 同一会话从读取历史到写入回复都持有同一把锁，避免并发消息打乱上下文。
        lock = self._locks.setdefault(incoming.session_id, asyncio.Lock())
        async with lock:
            started = monotonic()
            history = await self._store.load(incoming.session_id)
            user = self._message(Role.USER, text)
            if incoming.request_id is not None:
                user = replace(user, id=incoming.request_id)
            # 轨迹以用户消息编号作为轮次编号，重试时仍能对应同一轮。
            trace_token = start_trace(self._trace, incoming.session_id, user.id)
            turn_token = bind_turn(user.id)
            LOGGER.info(
                "会话开始 channel=%s chars=%d images=%d",
                incoming.channel,
                len(text),
                len(incoming.images),
            )
            try:
                await record_event(
                    "turn",
                    "start",
                    channel=incoming.channel,
                    proactive=incoming.proactive,
                    text_chars=len(text),
                )
                # 记忆和精力属于"人"，消息历史属于"这次会话"，两者用不同的键。
                subject = subject_for(incoming.session_id)
                memory = (
                    await self._memory.prepare(incoming.session_id, subject, text)
                    if self._memory
                    else MemoryContext()
                )
                if memory.references:
                    await record_event(
                        "memory",
                        "recalled",
                        count=len(memory.references),
                        references=list(memory.references),
                    )
                # 回忆只参与本轮推理，避免下一轮把回忆重复写进历史。
                style = await self._persona.hint(subject) if self._persona else ""
                context = tuple(
                    self._message(Role.SYSTEM, prompt)
                    for prompt in (style, memory.prompt)
                    if prompt
                )
                model_input = (
                    replace(user, images=incoming.images) if incoming.images else user
                )
                turn = active_task_turn.set((incoming.session_id, user.id))
                try:
                    answer = await self._generate(
                        (*context, *history, model_input), on_delta
                    )
                finally:
                    active_task_turn.reset(turn)
                if not answer.strip():
                    raise ValueError("模型返回了空回复")
                assistant = self._message(Role.ASSISTANT, answer)
                if incoming.request_id is not None:
                    assistant = replace(
                        assistant, id=incoming.request_id + ":assistant"
                    )
                await self._store.append(incoming.session_id, (user, assistant))
                if self._persona is not None:
                    await self._persona.replied(subject, incoming.proactive)
                if self._memory is not None:
                    await self._memory.after_reply(incoming.session_id, subject)
                await record_event("stop", "answered", reply_chars=len(answer))
                LOGGER.info(
                    "会话完成 channel=%s reply_chars=%d elapsed_ms=%d",
                    incoming.channel,
                    len(answer),
                    round((monotonic() - started) * 1000),
                )
            except Exception as exc:
                await record_event("stop", "failed", kind=type(exc).__name__)
                LOGGER.warning(
                    "会话失败 channel=%s kind=%s elapsed_ms=%d",
                    incoming.channel,
                    type(exc).__name__,
                    round((monotonic() - started) * 1000),
                )
                raise
            finally:
                end_trace(trace_token)
                reset_turn(turn_token)
        return Reply(
            incoming.session_id, incoming.channel, assistant, memory.references
        )

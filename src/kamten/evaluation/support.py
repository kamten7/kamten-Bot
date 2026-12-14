"""为离线评测提供确定性模型、计数器和内存适配器。"""

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from kamten.agent.tools import ToolRegistry, ToolResult
from kamten.application.conversation import Message
from kamten.media.creation import ImageProvider
from kamten.media.images import Picture
from kamten.memory.journal import MemoryItem
from kamten.models.client import (
    ModelError,
    ModelMessage,
    ModelResult,
    StreamFinished,
    TextDelta,
    ToolCall,
    Usage,
    conversation_messages,
)
from kamten.models.routing import ChatProvider
from kamten.tasks.store import Task, TaskState


@dataclass(slots=True)
class CaseStats:
    """记录单个评测用例的调用次数、用量和脱敏前的事件。"""

    # 传给模型线路的请求次数，流式请求按一次计算。
    model_calls: int = 0
    # 交给工具注册表执行的调用次数，包括参数错误和权限拒绝。
    tool_calls: int = 0
    # 服务返回的输入用量合计。没有任何一条报告用量时为空。
    prompt_tokens: int | None = None
    # 服务返回的输出用量合计。没有任何一条报告用量时为空。
    completion_tokens: int | None = None
    # 实际报告了完整输入和输出用量的模型请求次数。
    usage_calls: int = 0
    # 按发生顺序记录的阶段、状态和摘要信息。
    events: list[dict[str, Any]] = field(default_factory=list)

    def event(self, phase: str, status: str, **detail: Any) -> None:
        """追加一条只包含摘要的用例轨迹。"""
        self.events.append({"phase": phase, "status": status, "detail": detail})

    def add_usage(self, usage: Usage) -> None:
        """累计服务明确报告的两项用量，缺失时不猜测 token 数量。"""
        if usage.prompt_tokens is None or usage.completion_tokens is None:
            return
        self.usage_calls += 1
        self.prompt_tokens = (self.prompt_tokens or 0) + usage.prompt_tokens
        self.completion_tokens = (self.completion_tokens or 0) + usage.completion_tokens


class CountingModel:
    """包装模型线路，统计请求次数、用量并记录脱敏前的事件摘要。"""

    def __init__(self, inner: ChatProvider, stats: CaseStats) -> None:
        """绑定真实模型或确定性替身，以及当前用例的统计对象。"""
        self._inner = inner
        self._stats = stats

    @property
    def name(self) -> str:
        """沿用被包装线路的名称。"""
        return getattr(self._inner, "name", type(self._inner).__name__)

    def _result_event(
        self, messages: tuple[ModelMessage, ...], result: ModelResult
    ) -> None:
        """记录一次成功请求的输入长度、输出长度和工具调用数。"""
        self._stats.add_usage(result.usage)
        self._stats.event(
            "model",
            "ok",
            prompt_chars=sum(len(item.content or "") for item in messages),
            completion_chars=len(result.message.content or ""),
            calls=len(result.message.calls),
        )

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """执行整段请求，并记录成功或失败的摘要。"""
        self._stats.model_calls += 1
        try:
            result = await self._inner.complete(messages, tools)
        except Exception as exc:
            self._stats.event("model", "error", kind=type(exc).__name__, stream=False)
            raise
        self._result_event(messages, result)
        return result

    async def stream(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ):
        """执行流式请求；内层不支持流式时退回整段结果。"""
        inner_stream = getattr(self._inner, "stream", None)
        if inner_stream is None:
            result = await self.complete(messages, tools)
            if result.message.content:
                yield TextDelta(result.message.content)
            yield StreamFinished(result)
            return
        self._stats.model_calls += 1
        try:
            async for event in inner_stream(messages, tools):
                if isinstance(event, StreamFinished):
                    self._result_event(messages, event.result)
                yield event
        except Exception as exc:
            self._stats.event("model", "error", kind=type(exc).__name__, stream=True)
            raise

    async def respond(self, messages: tuple[Message, ...]) -> str:
        """适配会话层的整段接口，将内部消息转换成模型协议消息。"""
        result = await self.complete(conversation_messages(messages))
        content = result.message.content or ""
        if not content.strip():
            raise ModelError("invalid_response")
        return content


class CountingRegistry:
    """包装工具注册表，在保持原有权限与校验逻辑的同时统计调用。"""

    def __init__(self, inner: ToolRegistry, stats: CaseStats) -> None:
        """绑定工具注册表和当前用例的统计对象。"""
        self._inner = inner
        self._stats = stats

    def describe(self, allowed: frozenset[str]) -> tuple[dict, ...]:
        """直接返回内层注册表按权限计算的工具描述。"""
        return self._inner.describe(allowed)

    async def execute(self, call: ToolCall, allowed: frozenset[str]) -> ToolResult:
        """执行一次工具并记录工具名称与结果状态。"""
        self._stats.tool_calls += 1
        result = await self._inner.execute(call, allowed)
        self._stats.event(
            "tool", result.status, name=call.name, result_chars=len(result.content())
        )
        return result


class CountingImageProvider:
    """包装图像服务，统计真正执行了几次生成或编辑。"""

    def __init__(self, inner: ImageProvider) -> None:
        """绑定将要调用的图像服务。"""
        self._inner = inner
        self.calls = 0

    async def create(self, prompt: str, reference: Picture | None) -> bytes:
        """调用底层图像服务并递增调用次数。"""
        self.calls += 1
        return await self._inner.create(prompt, reference)


class ScriptedModel:
    """按固定脚本返回工具调用或最终文本，并保存每次收到的上下文。"""

    name = "scripted-eval"

    def __init__(self, script: list[dict[str, Any]]) -> None:
        """保存脚本步骤并初始化请求记录。"""
        self._script = script
        self.requests: list[tuple[tuple[ModelMessage, ...], tuple[dict, ...]]] = []

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """记录本轮输入，返回脚本对应步骤；步骤耗尽时报告响应无效。"""
        self.requests.append((messages, tools))
        index = len(self.requests) - 1
        if index >= len(self._script):
            raise ModelError("invalid_response")
        step = self._script[index]
        calls = []
        for item in step.get("calls", []):
            arguments = item.get("arguments", {})
            calls.append(
                ToolCall(
                    str(item["id"]),
                    str(item["name"]),
                    arguments
                    if isinstance(arguments, str)
                    else json.dumps(
                        arguments, ensure_ascii=False, separators=(",", ":")
                    ),
                )
            )
        return ModelResult(
            ModelMessage("assistant", step.get("content"), calls=tuple(calls))
        )


class FlakyProvider:
    """按预设次数失败后成功的最小模型线路，用于故障转移评测。"""

    def __init__(
        self,
        name: str,
        *,
        failures: int = 0,
        kind: str = "timeout",
        status: int | None = None,
        reply: str = "好的",
    ) -> None:
        """设置线路名称、剩余失败次数、错误类型和成功回复。"""
        self.name = name
        self.failures = failures
        self.kind = kind
        self.status = status
        self.reply = reply
        self.calls = 0

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """按剩余失败次数抛出模型错误，否则返回固定文本。"""
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise ModelError(self.kind, self.status)
        return ModelResult(ModelMessage("assistant", self.reply))


class FlakyStreamProvider:
    """第一次流式请求先输出片段再失败的线路，用于验证不保存半轮历史。"""

    name = "flaky-stream-eval"

    def __init__(self) -> None:
        """初始化为尚未调用的线路。"""
        self.calls = 0

    async def stream(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ):
        """首次先发一个片段再报告网络错误，后续请求返回完整回复。"""
        self.calls += 1
        if self.calls == 1:
            yield TextDelta("半截")
            raise ModelError("network")
        result = ModelResult(ModelMessage("assistant", "流式重试成功"))
        yield TextDelta(result.message.content)
        yield StreamFinished(result)


class RecordingModel:
    """记录收到的全部模型消息并返回固定文本，用于核对记忆是否注入。"""

    name = "recording-eval"

    def __init__(self, reply: str) -> None:
        """保存固定回复，并初始化消息记录。"""
        self.reply = reply
        self.received: list[tuple[ModelMessage, ...]] = []

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """保存本轮消息并返回固定回复。"""
        self.received.append(messages)
        return ModelResult(ModelMessage("assistant", self.reply))


class DelayedCaptioner:
    """为已知摘要图片提供可控延迟或失败的视觉描述替身。"""

    name = "delayed-caption-eval"

    def __init__(
        self,
        captions: dict[str, str],
        failures: set[str],
        delay_seconds: float,
    ) -> None:
        """按图片摘要保存描述、失败集合和每张图片的等待秒数。"""
        self.captions = captions
        self.failures = failures
        self.delay_seconds = delay_seconds

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """等待设定时间后返回该图片的描述，或报告视觉服务超时。"""
        picture = messages[-1].images[0]
        await asyncio.sleep(self.delay_seconds)
        if picture.digest in self.failures:
            raise ModelError("timeout")
        return ModelResult(ModelMessage("assistant", self.captions[picture.digest]))


class EvalJournal:
    """提供日记与笔记读取的内存替身，保留真实记忆组合逻辑。"""

    def __init__(self, notes: list[tuple[str, str]]) -> None:
        """按给定主体和正文建立带递增时间的笔记。"""
        base = datetime(2026, 1, 1, tzinfo=UTC)
        self.notes: dict[str, list[MemoryItem]] = {}
        for index, (subject, content) in enumerate(notes):
            self.notes.setdefault(subject, []).append(
                MemoryItem(
                    f"eval-note-{index}",
                    "note",
                    content,
                    base + timedelta(minutes=index),
                )
            )
        self.summarize_calls = 0

    async def recent(
        self, subject: str, *, limit: int = 20, kind: str | None = None
    ) -> tuple[MemoryItem, ...]:
        """按时间从近到远返回指定主体的笔记。"""
        items = [
            item for item in self.notes.get(subject, []) if kind in (None, item.kind)
        ]
        return tuple(
            sorted(items, key=lambda item: item.created_at, reverse=True)[:limit]
        )

    def all_notes(self, subject: str) -> tuple[MemoryItem, ...]:
        """返回该主体的全部笔记，供关键词召回替身扫描。"""
        return tuple(self.notes.get(subject, []))

    async def summarize(self, scope: str, subject: str, *, idle_before=None) -> bool:
        """记录摘要调用次数，离线评测不生成新日记。"""
        self.summarize_calls += 1
        return False


class EvalTaskStore:
    """复刻任务状态转换的内存队列，供 Worker 离线评测使用。"""

    def __init__(self) -> None:
        """初始化任务、租约截止时间、事件序列和编号计数。"""
        self.tasks: dict[str, Task] = {}
        self._deadlines: dict[str, float] = {}
        self.events: list[str] = []
        self._counter = 0
        self._clock = monotonic

    async def submit(
        self,
        scope: str,
        prompt: str,
        *,
        kind: str = "demo",
        timeout: float = 1.0,
        max_attempts: int = 1,
        delay: int = 0,
    ) -> Task:
        """创建一条排队任务并记录初始状态。"""
        self._counter += 1
        key = f"eval-task-{self._counter:02d}"
        task = Task(
            id=key,
            scope=scope,
            kind=kind,
            prompt=prompt,
            state=TaskState.QUEUED,
            attempts=0,
            max_attempts=max_attempts,
            timeout=timeout,
            delay=delay,
            lease=None,
            result=None,
            detail=None,
            created_at=datetime.now(UTC),
        )
        self.tasks[key] = task
        self.events.append("queued")
        return task

    def get(self, key: str) -> Task | None:
        """返回指定编号的最新任务快照。"""
        return self.tasks.get(key)

    async def claim(self, lease_seconds: float) -> Task | None:
        """领取最早排队的任务并签发新的租约标记。"""
        queued = [
            task for task in self.tasks.values() if task.state is TaskState.QUEUED
        ]
        if not queued:
            return None
        current = queued[0]
        task = replace(
            current,
            state=TaskState.RUNNING,
            attempts=current.attempts + 1,
            lease=f"eval-lease-{current.attempts + 1}",
            detail=None,
        )
        self.tasks[task.id] = task
        self._deadlines[task.id] = self._clock() + lease_seconds
        self.events.append("running")
        return task

    async def renew(self, task: Task, lease_seconds: float) -> bool:
        """只有持有未过期租约的执行者可以延长截止时间。"""
        current = self.tasks.get(task.id)
        if (
            current is None
            or current.state is not TaskState.RUNNING
            or current.lease != task.lease
            or self._deadlines.get(task.id, 0) <= self._clock()
        ):
            return False
        self._deadlines[task.id] = self._clock() + lease_seconds
        return True

    async def finish(
        self,
        task: Task,
        state: TaskState,
        *,
        result: str | None = None,
        detail: str | None = None,
    ) -> bool:
        """只有仍持有有效租约的执行者可以提交完成、失败或超时。"""
        if not await self.renew(task, 0):
            return False
        self._deadlines.pop(task.id, None)
        self.tasks[task.id] = replace(
            task,
            state=state,
            lease=None,
            result=result,
            detail=detail,
        )
        self.events.append(state.value)
        return True

    async def cancel(self, scope: str, key: str) -> bool:
        """取消同一会话中排队或执行中的任务，并使旧租约立即失效。"""
        current = self.tasks.get(key)
        if (
            current is None
            or current.scope != scope
            or current.state not in {TaskState.QUEUED, TaskState.RUNNING}
        ):
            return False
        self._deadlines.pop(key, None)
        self.tasks[key] = replace(
            current,
            state=TaskState.CANCELLED,
            lease=None,
            detail="user_cancelled",
        )
        self.events.append("cancelled")
        return True

    async def recover(self) -> int:
        """回收过期租约，有尝试预算的任务排队，其余保留为中断。"""
        count = 0
        now = self._clock()
        for key, current in list(self.tasks.items()):
            if (
                current.state is not TaskState.RUNNING
                or self._deadlines.get(key, 0) > now
            ):
                continue
            self._deadlines.pop(key, None)
            state = (
                TaskState.QUEUED
                if current.attempts < current.max_attempts
                else TaskState.INTERRUPTED
            )
            self.tasks[key] = replace(
                current,
                state=state,
                lease=None,
                detail="lease_expired",
            )
            self.events.append(state.value)
            count += 1
        return count


class BrokenTrace:
    """刻意让每次写入都失败的轨迹记录器，用于验证观测故障不影响回复。"""

    def __init__(self) -> None:
        """初始化写入尝试计数。"""
        self.attempts = 0

    async def record(self, event) -> None:
        """记录一次尝试并抛出系统错误。"""
        self.attempts += 1
        raise OSError("trace unavailable")

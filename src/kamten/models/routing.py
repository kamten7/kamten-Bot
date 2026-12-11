"""根据请求错误和线路状态管理重试与主备切换。"""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Protocol

from kamten.application.conversation import Message
from kamten.models.client import (
    ModelError,
    ModelMessage,
    ModelResult,
    StreamFinished,
    TextDelta,
    configured_model,
    conversation_messages,
)

LOGGER = logging.getLogger(__name__)


class ChatProvider(Protocol):
    """约定模型线路需要提供的名称与响应接口。"""

    @property
    def name(self) -> str:
        """提供可用于诊断的模型线路名称。"""
        ...

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """根据消息和可用工具生成下一条模型消息。"""
        ...

    async def stream(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> AsyncIterator[TextDelta | StreamFinished]:
        """按到达顺序产出文本增量，最后一项携带完整结果。"""
        ...


@dataclass(slots=True)
class Route:
    """保留一条模型线路和它的故障恢复状态。"""

    # 提供聊天响应的模型客户端。
    provider: ChatProvider
    # 连续失败的请求次数，一次请求内的多次重试合计一次。
    failures: int = 0
    # 下一次允许试探请求的单调时钟时刻。为空表示可正常使用。
    reopen_at: float | None = None
    # 是否已有一个请求在验证线路能否恢复。
    probing: bool = False


def transient(error: ModelError) -> bool:
    """判断错误是否可能通过短时间等待后重试解决。"""
    status = error.status
    return error.kind in {"network", "timeout"} or (
        status is not None and (status in {408, 429} or 500 <= status < 600)
    )


class RoutedModel:
    """按配置顺序尝试模型线路，并在连续失败后暂时避开故障线路。"""

    def __init__(
        self,
        providers: tuple[ChatProvider, ...],
        *,
        retries: int = 1,
        retry_delay: float = 0.25,
        failure_limit: int = 2,
        cooldown: float = 30.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        """配置线路顺序、重试次数、连续失败阈值和恢复等待时间。"""
        self._routes = tuple(Route(provider) for provider in providers)
        self._retries = retries
        self._retry_delay = retry_delay
        self._failure_limit = failure_limit
        self._cooldown = cooldown
        self._clock = clock

    def switch_preferred(self) -> bool:
        """把当前首选移到线路列表末尾。只有一条线路时返回 False。"""
        if len(self._routes) < 2:
            return False
        self._routes = (*self._routes[1:], self._routes[0])
        return True

    async def _attempt(
        self,
        provider: ChatProvider,
        messages: tuple[ModelMessage, ...],
        tools: tuple[dict, ...],
    ) -> ModelResult:
        """在同一线路上重试可恢复的请求错误，并逐次增加等待时间。"""
        for retry in range(self._retries + 1):
            try:
                return await provider.complete(messages, tools)
            except ModelError as exc:
                if retry >= self._retries or not transient(exc):
                    raise
                await asyncio.sleep(self._retry_delay * 2**retry)
        raise AssertionError("no provider attempt")

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """按顺序请求可用线路。请求参数错误直接上报，其余线路错误可尝试下一条。"""
        failure = ModelError("unavailable")
        for route in self._routes:
            if route.reopen_at is not None:
                if self._clock() < route.reopen_at or route.probing:
                    continue
                # 等待期结束后先放行一个请求，避免多个会话同时试探同一条故障线路。
                route.probing = True

            try:
                result = await self._attempt(route.provider, messages, tools)
            except ModelError as exc:
                if exc.status in {400, 413, 422}:
                    raise
                failure = exc
                route.failures += 1
                if route.failures >= self._failure_limit:
                    route.reopen_at = self._clock() + self._cooldown
                LOGGER.info("route=%s error=%s", route.provider.name, exc.kind)
            else:
                route.failures = 0
                route.reopen_at = None
                return result
            finally:
                route.probing = False
        raise failure

    async def stream(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> AsyncIterator[TextDelta | StreamFinished]:
        """按线路顺序尝试流式回复，已经输出过正文后不再切换线路。

        续接失败只发生在第一个片段之前，因此调用方不会看到两条线路混在一起的内容。
        """
        failure = ModelError("unavailable")
        for route in self._routes:
            if route.reopen_at is not None:
                if self._clock() < route.reopen_at or route.probing:
                    continue
                route.probing = True
            emitted = False
            try:
                async for event in self._route_stream(route.provider, messages, tools):
                    if isinstance(event, StreamFinished):
                        route.failures = 0
                        route.reopen_at = None
                    else:
                        emitted = True
                    yield event
                return
            except ModelError as exc:
                if emitted or exc.status in {400, 413, 422}:
                    raise
                failure = exc
                route.failures += 1
                if route.failures >= self._failure_limit:
                    route.reopen_at = self._clock() + self._cooldown
                LOGGER.info("route=%s error=%s", route.provider.name, exc.kind)
            finally:
                route.probing = False
        raise failure

    async def _route_stream(
        self,
        provider: ChatProvider,
        messages: tuple[ModelMessage, ...],
        tools: tuple[dict, ...],
    ) -> AsyncIterator[TextDelta | StreamFinished]:
        """优先使用线路的流式接口，只有整段接口时退化为一次完整回复。"""
        stream = getattr(provider, "stream", None)
        if stream is not None:
            async for event in stream(messages, tools):
                yield event
            return
        result = await self._attempt(provider, messages, tools)
        if result.message.content:
            yield TextDelta(result.message.content)
        yield StreamFinished(result)

    async def respond(self, messages: tuple[Message, ...]) -> str:
        """通过线路路由为现有会话生成一条可显示的文本回复。"""
        result = await self.complete(conversation_messages(messages))
        if not result.message.content:
            raise ModelError("invalid_response")
        return result.message.content


def positive_number(env: Mapping[str, str], name: str, default: float) -> float:
    """读取必须大于零且有限的数值配置。无效时报告字段名称。"""
    try:
        value = float(env.get(name, str(default)))
        if not math.isfinite(value) or value <= 0:
            raise ValueError
        return value
    except ValueError:
        raise ValueError(f"{name} 必须是有限正数") from None


def configured_router(env: Mapping[str, str]) -> RoutedModel | None:
    """根据环境变量组装主备线路。全部未配置时交由调用方使用离线模型。"""
    timeout = positive_number(env, "KAMTEN_MODEL_TIMEOUT", 15)
    cooldown = positive_number(env, "KAMTEN_MODEL_COOLDOWN", 30)
    try:
        retries = int(env.get("KAMTEN_MODEL_RETRIES", "1"))
        if not 0 <= retries <= 3:
            raise ValueError
    except ValueError:
        raise ValueError("KAMTEN_MODEL_RETRIES 必须是 0 至 3 的整数") from None

    primary = configured_model(env, timeout=timeout)
    standby = configured_model(env, prefix="KAMTEN_FALLBACK_", timeout=timeout)
    if primary is None:
        if standby is not None:
            raise ValueError("必须先配置主模型才能启用备用模型")
        return None
    providers = (primary,) if standby is None else (primary, standby)
    return RoutedModel(providers, retries=retries, cooldown=cooldown)

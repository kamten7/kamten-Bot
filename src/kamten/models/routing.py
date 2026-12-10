import asyncio
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Protocol

from kamten.application.conversation import Message
from kamten.models.client import (
    ModelError,
    ModelMessage,
    ModelResult,
    configured_model,
    conversation_messages,
)

LOGGER = logging.getLogger(__name__)


class ChatProvider(Protocol):
    @property
    def name(self) -> str: ...

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult: ...


@dataclass(slots=True)
class Route:
    provider: ChatProvider
    failures: int = 0
    reopen_at: float | None = None
    probing: bool = False


def transient(error: ModelError) -> bool:
    status = error.status
    return error.kind in {"network", "timeout"} or (
        status is not None and (status in {408, 429} or 500 <= status < 600)
    )


class RoutedModel:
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
        self._routes = tuple(Route(provider) for provider in providers)
        self._retries = retries
        self._retry_delay = retry_delay
        self._failure_limit = failure_limit
        self._cooldown = cooldown
        self._clock = clock

    def switch_preferred(self) -> bool:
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
        failure = ModelError("unavailable")
        for route in self._routes:
            if route.reopen_at is not None:
                if self._clock() < route.reopen_at or route.probing:
                    continue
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

    async def respond(self, messages: tuple[Message, ...]) -> str:
        result = await self.complete(conversation_messages(messages))
        if not result.message.content:
            raise ModelError("invalid_response")
        return result.message.content


def positive_number(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        value = float(env.get(name, str(default)))
        if not math.isfinite(value) or value <= 0:
            raise ValueError
        return value
    except ValueError:
        raise ValueError(f"{name} 必须是有限正数") from None


def configured_router(env: Mapping[str, str]) -> RoutedModel | None:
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

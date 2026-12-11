"""协调模型、工具和最终回复之间的多轮执行。"""

import asyncio
import hashlib
import logging
import math
from collections.abc import AsyncIterator, Callable
from time import monotonic
from uuid import uuid4

from kamten.agent.tools import ToolRegistry
from kamten.application.conversation import Message
from kamten.models.client import (
    ModelError,
    ModelMessage,
    ModelResult,
    StreamFinished,
    TextDelta,
    conversation_messages,
)
from kamten.models.routing import ChatProvider
from kamten.observability.logging import bind_turn, current_turn_id, reset_turn
from kamten.observability.trace import record_event

LOGGER = logging.getLogger(__name__)


class ToolLoop:
    """在限定的时间和调用次数内完成一次带工具的会话请求。"""

    def __init__(
        self,
        model: ChatProvider,
        registry: ToolRegistry,
        allowed_tools: Callable[[], frozenset[str]],
        *,
        max_rounds: int = 4,
        timeout: float = 30,
        max_calls: int = 12,
    ) -> None:
        """绑定模型和工具权限，并校验每次会话请求的执行上限。

        allowed_tools 每次调用时给出当时允许使用的工具名。timeout 的单位为秒。
        """
        if (
            max_rounds < 1
            or max_calls < 1
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("工具轮次、调用数和超时必须为正数")
        self._model = model
        self._registry = registry
        self._allowed_tools = allowed_tools
        self._max_rounds = max_rounds
        self._timeout = timeout
        self._max_calls = max_calls

    async def respond(self, messages: tuple[Message, ...]) -> str:
        """执行一个完整会话请求，返回最终文本并记录结束原因。

        取消会继续向上传递。达到总耗时上限时返回统一的模型超时错误。
        """
        # 会话层已经绑定轮次时复用同一个编号，让日志和调试轨迹能对上。
        token = None if current_turn_id() else bind_turn(uuid4().hex)
        try:
            async with asyncio.timeout(self._timeout):
                answer = await self._respond(list(conversation_messages(messages)))
        except asyncio.CancelledError:
            LOGGER.info("stop=cancelled")
            raise
        except TimeoutError:
            LOGGER.info("stop=turn_timeout")
            raise ModelError("turn_timeout") from None
        except ModelError as exc:
            LOGGER.info("stop=%s", exc.kind)
            raise
        else:
            LOGGER.info("stop=answered")
            return answer
        finally:
            reset_turn(token)

    async def stream(self, messages: tuple[Message, ...]) -> AsyncIterator[str]:
        """以流式方式执行会话请求，按到达顺序产出文本增量。

        工具轮次里模型提前写出的说明也会下发，界面据此显示「先解释再干活」的过程；
        会话层以最后一轮正文为准落库，因此增量总和可能多于最终回答。取消、超时和
        模型错误与 respond 一致，都会中断迭代。
        """
        token = None if current_turn_id() else bind_turn(uuid4().hex)
        try:
            async with asyncio.timeout(self._timeout):
                async for chunk in self._respond_stream(
                    list(conversation_messages(messages))
                ):
                    yield chunk
        except asyncio.CancelledError:
            LOGGER.info("stop=cancelled")
            raise
        except TimeoutError:
            LOGGER.info("stop=turn_timeout")
            raise ModelError("turn_timeout") from None
        except ModelError as exc:
            LOGGER.info("stop=%s", exc.kind)
            raise
        else:
            LOGGER.info("stop=answered")
        finally:
            reset_turn(token)

    async def _request_event(
        self, index: int, final_round: bool, granted: frozenset[str]
    ) -> None:
        """在向模型发起一轮请求前记录轨迹和日志。"""
        await record_event(
            "round",
            "request",
            round=index,
            final=final_round,
            tools=sorted(granted),
        )
        LOGGER.info("round=%d phase=request", index)

    async def _settle(
        self,
        result: ModelResult,
        history: list[ModelMessage],
        seen: set[str],
        index: int,
        final_round: bool,
        granted: frozenset[str],
        elapsed: float,
    ) -> str | None:
        """记录本轮用量并处理工具调用。

        需要执行工具时执行完毕后返回空，得到最终回答时返回正文。重复编号、超出调用
        预算和最后一轮仍在调用工具都按统一错误中止。
        """
        block = result.message
        LOGGER.info(
            "round=%d phase=response ms=%d prompt=%s completion=%s",
            index,
            elapsed,
            result.usage.prompt_tokens,
            result.usage.completion_tokens,
        )
        await record_event(
            "model",
            "ok",
            round=index,
            duration_ms=round(elapsed),
            prompt_tokens=result.usage.prompt_tokens,
            completion_tokens=result.usage.completion_tokens,
            calls=len(block.calls),
        )
        if not block.calls:
            if block.content and block.content.strip():
                return block.content
            raise ModelError("invalid_response")
        if final_round:
            raise ModelError("round_budget")

        ids = {call.id for call in block.calls}
        if len(ids) != len(block.calls) or ids & seen:
            raise ModelError("duplicate_tool_call")
        if len(seen) + len(ids) > self._max_calls:
            raise ModelError("tool_budget")
        seen.update(ids)
        history.append(block)
        for call in block.calls:
            call_ref = hashlib.sha256(call.id.encode()).hexdigest()[:12]
            # 同时检查模型看到的权限和当前权限，防止工具执行期间权限收回后继续使用。
            call_started = monotonic()
            outcome = await self._registry.execute(
                call, granted & self._allowed_tools()
            )
            LOGGER.info(
                "round=%d call=%s status=%s",
                index,
                call_ref,
                outcome.status,
            )
            await record_event(
                "tool",
                outcome.status,
                round=index,
                name=call.name,
                arguments=call.arguments,
                duration_ms=round((monotonic() - call_started) * 1000),
                result_chars=len(outcome.content()),
            )
            history.append(
                ModelMessage("tool", outcome.content(), tool_call_id=call.id)
            )
        return None

    async def _respond(self, history: list[ModelMessage]) -> str:
        """依次向模型提交上下文、执行工具并回传结果，直至得到回复。"""
        seen: set[str] = set()
        for index in range(1, self._max_rounds + 1):
            # 最后一轮保留给最终回答，避免调用工具后没有机会读取结果。
            final_round = index == self._max_rounds
            granted = frozenset() if final_round else self._allowed_tools()
            tools = self._registry.describe(granted)
            started = monotonic()
            await self._request_event(index, final_round, granted)
            result = await self._model.complete(tuple(history), tools)
            answer = await self._settle(
                result,
                history,
                seen,
                index,
                final_round,
                granted,
                (monotonic() - started) * 1000,
            )
            if answer is not None:
                return answer
        raise ModelError("round_budget")

    async def _respond_stream(self, history: list[ModelMessage]) -> AsyncIterator[str]:
        """流式执行同样的多轮流程，每收到一段正文就立即下发。"""
        seen: set[str] = set()
        for index in range(1, self._max_rounds + 1):
            final_round = index == self._max_rounds
            granted = frozenset() if final_round else self._allowed_tools()
            tools = self._registry.describe(granted)
            started = monotonic()
            await self._request_event(index, final_round, granted)
            result: ModelResult | None = None
            stream = getattr(self._model, "stream", None)
            if stream is None:
                # 只实现整段接口的模型退化为一次下发，保证调用方无需区分。
                result = await self._model.complete(tuple(history), tools)
                if result.message.content:
                    yield result.message.content
            else:
                async for event in stream(tuple(history), tools):
                    if isinstance(event, StreamFinished):
                        result = event.result
                    elif isinstance(event, TextDelta):
                        yield event.text
            if result is None:
                raise ModelError("invalid_response")
            answer = await self._settle(
                result,
                history,
                seen,
                index,
                final_round,
                granted,
                (monotonic() - started) * 1000,
            )
            if answer is not None:
                return
        raise ModelError("round_budget")

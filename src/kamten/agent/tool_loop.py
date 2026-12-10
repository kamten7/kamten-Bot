import asyncio
import hashlib
import logging
import math
from collections.abc import Callable
from time import monotonic
from uuid import uuid4

from kamten.agent.tools import ToolRegistry
from kamten.application.conversation import Message
from kamten.models.client import ModelError, ModelMessage, conversation_messages
from kamten.models.routing import ChatProvider

LOGGER = logging.getLogger(__name__)


class ToolLoop:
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
        turn = uuid4().hex
        try:
            async with asyncio.timeout(self._timeout):
                answer = await self._respond(
                    list(conversation_messages(messages)), turn
                )
        except asyncio.CancelledError:
            LOGGER.info("turn=%s stop=cancelled", turn)
            raise
        except TimeoutError:
            LOGGER.info("turn=%s stop=turn_timeout", turn)
            raise ModelError("turn_timeout") from None
        except ModelError as exc:
            LOGGER.info("turn=%s stop=%s", turn, exc.kind)
            raise
        LOGGER.info("turn=%s stop=answered", turn)
        return answer

    async def _respond(self, history: list[ModelMessage], turn: str) -> str:
        seen: set[str] = set()
        for index in range(1, self._max_rounds + 1):
            final_round = index == self._max_rounds
            granted = frozenset() if final_round else self._allowed_tools()
            tools = self._registry.describe(granted)
            started = monotonic()
            LOGGER.info("turn=%s round=%d phase=request", turn, index)
            result = await self._model.complete(tuple(history), tools)
            LOGGER.info(
                "turn=%s round=%d phase=response ms=%d prompt=%s completion=%s",
                turn,
                index,
                (monotonic() - started) * 1000,
                result.usage.prompt_tokens,
                result.usage.completion_tokens,
            )
            block = result.message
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
                outcome = await self._registry.execute(
                    call, granted & self._allowed_tools()
                )
                LOGGER.info(
                    "turn=%s round=%d call=%s status=%s",
                    turn,
                    index,
                    call_ref,
                    outcome.status,
                )
                history.append(
                    ModelMessage("tool", outcome.content(), tool_call_id=call.id)
                )
        raise ModelError("round_budget")

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.conversation import Conversation, MemoryStore
from kamten.models.offline import OfflineModel
from kamten.models.routing import ChatProvider


def build_conversation(
    model: ChatProvider | None, *, max_rounds: int, timeout: float
) -> Conversation:
    tools = ToolLoop(
        model or OfflineModel(),
        builtin_tools(),
        lambda: frozenset({"count_text", "current_time"}),
        max_rounds=max_rounds,
        timeout=timeout,
    )
    return Conversation(tools, MemoryStore())

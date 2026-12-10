"""为各聊天渠道组装共用的会话服务。"""

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.conversation import Conversation, MemoryStore
from kamten.models.offline import OfflineModel
from kamten.models.routing import ChatProvider


def build_conversation(
    model: ChatProvider | None, *, max_rounds: int, timeout: float
) -> Conversation:
    """组装模型、内置工具和进程内会话存储。

    model 为空时使用离线模型。max_rounds 包含最终回复轮次，timeout 以秒计。
    """
    tools = ToolLoop(
        model or OfflineModel(),
        builtin_tools(),
        lambda: frozenset({"count_text", "current_time"}),
        max_rounds=max_rounds,
        timeout=timeout,
    )
    return Conversation(tools, MemoryStore())

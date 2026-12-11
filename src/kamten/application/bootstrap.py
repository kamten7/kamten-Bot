"""为各聊天渠道组装共用的会话服务。"""

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.conversation import (
    Conversation,
    ConversationMemory,
    ConversationPersona,
    ConversationStore,
    MemoryStore,
)
from kamten.models.offline import OfflineModel
from kamten.models.routing import ChatProvider
from kamten.tasks.commands import delegation_tools
from kamten.tasks.store import TaskStore


def build_conversation(
    model: ChatProvider | None,
    *,
    max_rounds: int,
    timeout: float,
    store: ConversationStore | None = None,
    memory: ConversationMemory | None = None,
    persona: ConversationPersona | None = None,
    tasks: TaskStore | None = None,
) -> Conversation:
    """组装模型、内置工具和会话存储。store 为空时使用进程内历史。

    model 为空时使用离线模型。max_rounds 包含最终回复轮次，timeout 以秒计。
    """
    extra = delegation_tools(tasks) if tasks is not None else ()
    names = frozenset({"count_text", "current_time", *(tool.name for tool in extra)})
    tools = ToolLoop(
        model or OfflineModel(),
        builtin_tools(*extra),
        lambda: names,
        max_rounds=max_rounds,
        timeout=timeout,
    )
    return Conversation(
        tools,
        store if store is not None else MemoryStore(),
        memory=memory,
        persona=persona,
    )

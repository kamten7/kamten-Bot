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
from kamten.focus.modes import MODE_TOOLS, Focus
from kamten.focus.tools import focus_tools
from kamten.memory.search import MemorySearch, recall_tools
from kamten.models.offline import OfflineModel
from kamten.models.routing import ChatProvider
from kamten.observability.trace import TraceRecorder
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
    focus: Focus | None = None,
    trace: TraceRecorder | None = None,
    search: MemorySearch | None = None,
) -> Conversation:
    """组装模型、内置工具和会话存储。store 为空时使用进程内历史。

    model 为空时使用离线模型。max_rounds 包含最终回复轮次，timeout 以秒计。
    trace 为空时不记录调试轨迹。search 非空时提供按当前主体检索记忆的工具。
    """
    shared = delegation_tools(tasks) if tasks is not None else ()
    scoped = focus_tools(focus) if focus is not None else ()
    recall = recall_tools(search) if search is not None else ()
    basics = frozenset({"count_text", "current_time"})
    names = basics | {tool.name for tool in (*shared, *recall)}

    def allowed() -> frozenset[str]:
        """聚焦时保留只读记忆检索，并按当前授权提供模式工具。"""
        run = focus.current() if focus is not None else None
        return (
            basics | {tool.name for tool in recall} | MODE_TOOLS[run.mode]
            if run is not None
            else names
        )

    tools = ToolLoop(
        model or OfflineModel(),
        builtin_tools(*shared, *scoped, *recall),
        allowed,
        max_rounds=max_rounds,
        timeout=timeout,
    )
    return Conversation(
        tools,
        store if store is not None else MemoryStore(),
        memory=memory,
        persona=persona,
        trace=trace,
    )

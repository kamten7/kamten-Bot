"""采集可脱敏的会话与工具轨迹，供本机只读调试面板查询。

轨迹只保存阶段、状态、耗时、用量和截断后的摘要，不保存完整模型上下文。
任何写入失败都只记录日志，不能影响正常对话。
"""

import json
import logging
import re
from collections import deque
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import asyncpg

LOGGER = logging.getLogger(__name__)

# 单条轨迹文本和详情字段的最大长度，避免导出文件无限增长。
MAX_TEXT = 240
MAX_DETAIL = 1200
# 内存模式保留的事件数。持久模式由保留期清理。
MAX_EVENTS = 4000
# 同一轮轨迹最多返回的事件数，避免超大导出拖垮页面。
MAX_TURN_EVENTS = 2000

# 覆盖常见密钥、连接地址和鉴权头的脱敏规则。
REDACTIONS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(?:postgres|postgresql|redis|rediss)://[^\s\"']+"),
    re.compile(
        r"(?i)(?:api[_-]?key|access[_-]?token|token|password|secret)\s*[=:]\s*[^\s,;，。]+"
    ),
)
MASK = "[已脱敏]"
# 字段名本身表示凭据时，无论值内容如何都整体替换；用量字段名不含这些整词。
SENSITIVE_KEY = re.compile(
    r"(?i)^(?:api[_-]?key|access[_-]?token|token|secret|password|passwd|authorization|credential)$"
)


def redact(value: str, limit: int = MAX_TEXT) -> str:
    """去除常见密钥形态并压缩长度，只保留可展示的摘要。

    value 为空时返回空字符串；limit 限制返回字符数，超出部分用省略号代替。
    """
    text = value if isinstance(value, str) else str(value)
    for pattern in REDACTIONS:
        text = pattern.sub(MASK, text)
    text = " ".join(text.split())
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def mask(value: Any, depth: int = 0) -> Any:
    """递归脱敏轨迹详情中的字符串、对象和列表。

    depth 控制嵌套层数，超过四层的结构只保留字符串摘要。
    """
    if depth > 4:
        return "…"
    if isinstance(value, str):
        return redact(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:24]:
            label = redact(str(key), 40)
            result[label] = (
                MASK if SENSITIVE_KEY.search(str(key)) else mask(item, depth + 1)
            )
        return result
    if isinstance(value, (list, tuple)):
        return [mask(item, depth + 1) for item in list(value)[:24]]
    return redact(str(value))


@dataclass(frozen=True, slots=True)
class TraceEvent:
    """一条按时间排列的轨迹事件。"""

    # 事件所属的会话范围。
    scope: str
    # 同一轮对话共享的编号。
    turn_id: str
    # 事件阶段，例如 turn、round、model、tool、memory。
    phase: str
    # 该阶段的结果，例如 request、ok、answered、failed。
    status: str | None
    # 脱敏后的补充信息，内容由各阶段决定。
    detail: dict[str, Any]
    # 事件发生时刻。
    created_at: datetime

    def public(self) -> dict:
        """转换为可直接返回给浏览器的结构。"""
        return {
            "phase": self.phase,
            "status": self.status,
            "detail": self.detail,
            "created_at": self.created_at.isoformat(),
        }


def build_turns(events: list[TraceEvent], limit: int) -> list[dict]:
    """按轮次聚合事件，并只保留最近的 limit 轮。"""
    groups: dict[str, list[TraceEvent]] = {}
    order: list[str] = []
    for event in sorted(events, key=lambda item: item.created_at):
        if event.turn_id not in groups:
            groups[event.turn_id] = []
            order.append(event.turn_id)
        groups[event.turn_id].append(event)
    turns = []
    for turn_id in order[-limit:]:
        items = groups[turn_id]
        status = "running"
        for item in items:
            if item.phase == "stop":
                status = item.status or "stopped"
        turns.append(
            {
                "turn_id": turn_id,
                "started_at": items[0].created_at.isoformat(),
                "status": status,
                "events": [item.public() for item in items],
            }
        )
    return turns


class TraceRecorder(Protocol):
    """约定轨迹写入和面板读取的接口。"""

    async def record(self, event: TraceEvent) -> None:
        """追加一条已经脱敏的事件。"""
        ...

    async def turns(self, scope: str, limit: int = 30) -> list[dict]:
        """返回指定会话最近的轮次，最新的一轮排在最后。"""
        ...

    async def purge(self, before: datetime) -> int:
        """删除早于指定时刻的事件，返回删除数量。"""
        ...

    async def count(self) -> int:
        """返回当前保留的事件数量。"""
        ...


@dataclass(frozen=True, slots=True)
class TraceContext:
    """当前异步任务正在写入的轨迹目标。"""

    # 负责持久化事件的对象。
    recorder: TraceRecorder
    # 事件所属的会话范围。
    scope: str
    # 同一轮对话共享的编号。
    turn_id: str

    async def write(
        self, phase: str, status: str | None, detail: dict[str, Any]
    ) -> None:
        """写出事件，并在临时故障时保持对话可用。"""
        event = TraceEvent(
            self.scope,
            self.turn_id,
            phase,
            status,
            mask(detail),
            datetime.now(UTC),
        )
        try:
            await self.recorder.record(event)
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            TimeoutError,
        ) as exc:
            LOGGER.warning("轨迹暂不可写，错误类型为 %s", type(exc).__name__)


# 轨迹只在当前请求的异步任务中可见，避免并发会话互相串线。
_current: ContextVar[TraceContext | None] = ContextVar("kamten_trace", default=None)


def start_trace(
    recorder: TraceRecorder | None, scope: str, turn_id: str
) -> Token | None:
    """开启当前请求的轨迹上下文，未配置时返回空标记。"""
    if recorder is None:
        return None
    return _current.set(TraceContext(recorder, scope, turn_id))


def end_trace(token: Token | None) -> None:
    """恢复进入请求前的轨迹上下文。"""
    if token is not None:
        _current.reset(token)


async def record_event(phase: str, status: str | None = None, **detail: Any) -> None:
    """向当前请求的轨迹追加事件，没有上下文时静默跳过。"""
    context = _current.get()
    if context is not None:
        await context.write(phase, status, detail)


class MemoryTrace:
    """在没有数据库时保留有限的事件，支持离线联调与测试。"""

    def __init__(self, limit: int = MAX_EVENTS) -> None:
        """按固定容量保存事件，超出后丢弃最早的一条。"""
        self._events: deque[TraceEvent] = deque(maxlen=limit)

    async def record(self, event: TraceEvent) -> None:
        """追加事件。"""
        self._events.append(event)

    async def turns(self, scope: str, limit: int = 30) -> list[dict]:
        """返回指定会话的最近轮次。"""
        events = [event for event in self._events if event.scope == scope]
        return build_turns(events[-limit * 40 :], limit)

    async def purge(self, before: datetime) -> int:
        """删除过期事件并返回数量。"""
        kept = [event for event in self._events if event.created_at >= before]
        removed = len(self._events) - len(kept)
        self._events.clear()
        self._events.extend(kept)
        return removed

    async def count(self) -> int:
        """返回内存中的事件数量。"""
        return len(self._events)


class PostgresTrace:
    """在 PostgreSQL 中保存可保留期清理的轨迹。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """使用应用共享连接池。"""
        self._pool = pool

    async def record(self, event: TraceEvent) -> None:
        """写入一条 JSONB 事件。"""
        await self._pool.execute(
            """
            INSERT INTO kamten_turn_trace(scope,turn_id,phase,status,detail,created_at)
            VALUES ($1,$2,$3,$4,$5::jsonb,$6)
            """,
            event.scope,
            event.turn_id,
            event.phase,
            event.status,
            json.dumps(event.detail, ensure_ascii=False),
            event.created_at,
        )

    async def turns(self, scope: str, limit: int = 30) -> list[dict]:
        """读取最近的原始事件并按轮次聚合。"""
        rows = await self._pool.fetch(
            """
            SELECT turn_id,phase,status,detail,created_at FROM kamten_turn_trace
            WHERE scope=$1 ORDER BY seq DESC LIMIT $2
            """,
            scope,
            min(MAX_TURN_EVENTS, max(limit, 1) * 40),
        )
        events = []
        for row in reversed(rows):
            detail = row["detail"]
            if isinstance(detail, str):
                try:
                    detail = json.loads(detail)
                except ValueError:
                    detail = {}
            events.append(
                TraceEvent(
                    scope,
                    row["turn_id"],
                    row["phase"],
                    row["status"],
                    detail if isinstance(detail, dict) else {},
                    row["created_at"],
                )
            )
        return build_turns(events, limit)

    async def purge(self, before: datetime) -> int:
        """删除超过保留期的事件并返回数量。"""
        return (
            await self._pool.fetchval(
                """
                WITH removed AS (
                    DELETE FROM kamten_turn_trace WHERE created_at < $1 RETURNING 1
                ) SELECT count(*) FROM removed
                """,
                before,
            )
            or 0
        )

    async def count(self) -> int:
        """返回保留的事件数量。"""
        return await self._pool.fetchval("SELECT count(*) FROM kamten_turn_trace") or 0

"""按会话排队处理 QQ 消息，并合并短时间内的群聊输入。"""

import asyncio
import logging
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic, time

from kamten.channels.qq.onebot import Event

LOGGER = logging.getLogger(__name__)
MAX_SESSIONS = 128
MAX_PENDING = 64
MAX_BATCH = 20
MAX_SEEN = 4096
SEEN_TTL = 600.0


@dataclass(slots=True)
class Pending:
    """保留单个会话的待处理事件和执行任务。"""

    # 按到达顺序保存待处理事件及其本地入队时刻。
    events: deque[tuple[float, Event]] = field(default_factory=deque)
    # 负责处理当前会话队列的异步任务。尚未分配任务时为空。
    worker: asyncio.Task | None = None


class ChatQueue:
    """对入站事件进行临时去重，同会话串行处理，不同会话独立执行。"""

    def __init__(
        self,
        handle: Callable[[tuple[Event, ...]], Awaitable[None]],
        *,
        debounce: float = 1.0,
        cold_start_grace: float = 120,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time,
    ) -> None:
        """设置事件处理函数、群聊等待窗口和允许重放的时间范围。

        clock 用于计算等待和去重期限，wall_clock 用于比较网关事件的时间。
        """
        self._handle = handle
        self._debounce = debounce
        self._clock = clock
        self._oldest_at_start = wall_clock() - cold_start_grace
        self._seen: OrderedDict[tuple[str, str, int | str], float] = OrderedDict()
        self._sessions: dict[str, Pending] = {}
        self._closed = False

    def submit(self, event: Event) -> bool:
        """同步接收入站事件。成功进入队列时返回 True。"""
        if self._closed:
            return False
        event_id = event.message_id if event.message_id is not None else event.notice_id
        if event_id is None or (
            event.timestamp and event.timestamp < self._oldest_at_start
        ):
            return False
        now = self._clock()
        while self._seen and next(iter(self._seen.values())) <= now - SEEN_TTL:
            self._seen.popitem(last=False)
        key = (event.session, event.kind, event_id)
        if key in self._seen:
            return False

        pending = self._sessions.get(event.session)
        if pending is None:
            if len(self._sessions) >= MAX_SESSIONS:
                return False
            pending = self._sessions[event.session] = Pending()
            pending.worker = asyncio.create_task(self._work(event.session, pending))
        if len(pending.events) >= MAX_PENDING:
            return False
        self._seen[key] = now
        if len(self._seen) > MAX_SEEN:
            self._seen.popitem(last=False)
        pending.events.append((now, event))
        return True

    async def _work(self, session: str, pending: Pending) -> None:
        """持续处理某个会话，每次处理一条私聊消息或一批群聊消息。"""
        try:
            while pending.events:
                first, event = pending.events[0]
                group = event.target.group_id is not None
                if group and self._debounce and len(pending.events) < MAX_BATCH:
                    last = pending.events[-1][0]
                    # 新消息可以延长本批等待时间，但连续刷屏也不能让最早的消息无限等待。
                    delay = min(last + self._debounce, first + 3 * self._debounce)
                    delay -= self._clock()
                    if delay > 0:
                        await asyncio.sleep(delay)
                        continue

                count = min(len(pending.events), MAX_BATCH) if group else 1
                batch = [pending.events.popleft()[1] for _ in range(count)]
                # 只在当前批次内按事件时间排序。同一时刻保持接收顺序，迟到事件不会改写之前的对话。
                batch.sort(key=lambda item: item.timestamp)
                try:
                    await self._handle(tuple(batch))
                except Exception as exc:
                    LOGGER.warning("QQ batch failed error=%s", type(exc).__name__)
        finally:
            self._sessions.pop(session, None)

    async def idle(self) -> None:
        """等待当前队列中的会话处理完所有事件。"""
        while self._sessions:
            await asyncio.gather(
                *(entry.worker for entry in self._sessions.values() if entry.worker),
                return_exceptions=True,
            )

    async def close(self) -> None:
        """停止接收新消息，取消进行中的会话任务并清理队列。"""
        self._closed = True
        tasks = tuple(entry.worker for entry in self._sessions.values() if entry.worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._sessions.clear()

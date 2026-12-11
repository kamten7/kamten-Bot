"""记录任务结果的待通知状态，防止重启后重复发送。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import asyncpg

from kamten.application.conversation import new_id
from kamten.channels.qq.onebot import (
    ActionRejected,
    DeliveryUnknown,
    GatewayUnavailable,
)
from kamten.tasks.store import Task, TaskStore

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Notice:
    """一次已领取但仍待确认的结果通知。"""

    # 已进入终态的任务及其文本产物。
    task: Task
    # 本次发送独有的确认标记。
    token: str


class NoticeStore:
    """用持久记录区分待发、已投递和无法确认的结果。"""

    def __init__(self, tasks: TaskStore) -> None:
        """复用任务存储的 PostgreSQL 连接。"""
        self.tasks = tasks
        self.pool = tasks.pool

    async def pending(self, scope: str) -> tuple[Task, ...]:
        """列出会话尚未确认的终态任务。"""
        rows = await self.pool.fetch(
            """
            SELECT t.* FROM kamten_task_notices n JOIN kamten_tasks t ON n.task_id=t.id
            WHERE t.scope=$1 AND n.state='pending' ORDER BY n.created_at,n.task_id LIMIT 30
            """,
            scope,
        )
        return tuple(Task.from_row(row) for row in rows)

    async def state(self, scope: str, key: str) -> dict | None:
        """返回发送结果和需要人工核对的回执编号。"""
        row = await self.pool.fetchrow(
            """
            SELECT n.state,n.attempts,n.echo FROM kamten_task_notices n
            JOIN kamten_tasks t ON t.id=n.task_id WHERE t.scope=$1 AND n.task_id=$2
            """,
            scope,
            key,
        )
        return dict(row) if row else None

    async def acknowledge(self, scope: str, key: str) -> bool:
        """记录本机界面或命令行已查看此任务。"""
        return (
            await self.pool.fetchval(
                """
            UPDATE kamten_task_notices n SET state='sent'
            FROM kamten_tasks t WHERE n.task_id=t.id AND t.scope=$1 AND n.task_id=$2
            AND n.state='pending' RETURNING TRUE
            """,
                scope,
                key,
            )
            is True
        )

    async def claim(self, scopes: tuple[str, ...]) -> Notice | None:
        """领取一个可发送的结果，并把失去确认机会的旧发送标为待核对。"""
        if not scopes:
            return None
        async with self.pool.acquire() as db, db.transaction():
            await db.execute(
                """
                UPDATE kamten_task_notices n SET state='unknown', token=NULL, lease_until=NULL
                FROM kamten_tasks t WHERE n.task_id=t.id AND t.scope=ANY($1::text[])
                    AND n.state='sending' AND n.lease_until<=now()
                """,
                scopes,
            )
            token = new_id()
            row = await db.fetchrow(
                """
                WITH chosen AS (
                    SELECT n.task_id FROM kamten_task_notices n JOIN kamten_tasks t ON t.id=n.task_id
                    WHERE t.scope=ANY($1::text[]) AND n.state='pending' AND n.available_at<=now()
                    ORDER BY n.created_at,n.task_id FOR UPDATE OF n SKIP LOCKED LIMIT 1
                ), claimed AS (
                    UPDATE kamten_task_notices n SET state='sending', attempts=attempts+1,
                        token=$2,lease_until=now()+interval '30 seconds'
                    FROM chosen WHERE n.task_id=chosen.task_id RETURNING n.task_id
                )
                SELECT t.* FROM kamten_tasks t JOIN claimed ON t.id=claimed.task_id
                """,
                scopes,
                token,
            )
            return Notice(Task.from_row(row), token) if row is not None else None

    async def settle(self, notice: Notice, state: str, echo: str | None = None) -> None:
        """确认当前尝试，明确未发出的消息可有限重试。"""
        if state not in {"sent", "unsent", "unknown", "rejected"}:
            raise ValueError("无效的通知状态")
        await self.pool.execute(
            """
            UPDATE kamten_task_notices SET
                state=CASE WHEN $3='unsent' THEN
                    CASE WHEN attempts<3 THEN 'pending' ELSE 'rejected' END ELSE $3 END,
                echo=$4,token=NULL,lease_until=NULL,available_at=now()+interval '2 seconds'
            WHERE task_id=$1 AND token=$2 AND state='sending'
            """,
            notice.task.id,
            notice.token,
            state,
            echo,
        )


class Notifier:
    """发送可确定投递范围的通知，将确认丢失留给人工核对。"""

    def __init__(
        self,
        store: NoticeStore,
        scopes: tuple[str, ...],
        send: Callable[[Task], Awaitable[None]],
        available: Callable[[], bool],
    ) -> None:
        """绑定受授权的会话范围、发送方法和连接状态。"""
        self.store, self.scopes, self.send, self.available = (
            store,
            scopes,
            send,
            available,
        )

    async def once(self) -> bool:
        """尝试发送一条通知，返回是否处理了任务。"""
        if not self.available():
            return False
        notice = await self.store.claim(self.scopes)
        if notice is None:
            return False
        try:
            await self.send(notice.task)
        except GatewayUnavailable:
            await self.store.settle(notice, "unsent")
        except DeliveryUnknown as exc:
            # 已开始写入网络时无法证明没有送达，不能自动再发。
            await self.store.settle(notice, "unknown", exc.echo)
        except ActionRejected:
            await self.store.settle(notice, "rejected")
        else:
            await self.store.settle(notice, "sent")
        return True

    async def run(self) -> None:
        """持续补发确认为待发送的结果。"""
        while True:
            try:
                processed = await self.once()
                if processed:
                    continue
            except (
                asyncpg.PostgresError,
                asyncpg.InterfaceError,
                OSError,
                TimeoutError,
            ) as exc:
                LOGGER.warning("任务通知暂不可用，类型为 %s", type(exc).__name__)
            await asyncio.sleep(1)

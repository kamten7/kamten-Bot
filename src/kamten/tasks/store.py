"""保存任务、执行租约及按发生顺序排列的状态记录。"""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

import asyncpg

from kamten.application.conversation import new_id
from kamten.storage.postgres import lock_session


class TaskState(StrEnum):
    """任务的合法状态。完成后不能重新领用同一编号。"""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


FINAL_STATES = frozenset(
    {
        TaskState.DONE,
        TaskState.FAILED,
        TaskState.TIMEOUT,
        TaskState.CANCELLED,
        TaskState.INTERRUPTED,
    }
)
MAX_ACTIVE = 16


@dataclass(frozen=True, slots=True)
class Task:
    """持久任务的状态快照。"""

    # 可分享给当前会话查询的随机编号。
    id: str
    # 任务所属的渠道会话，查询时必须匹配。
    scope: str
    # 执行类型。text 调用文字助手，demo 是无外部依赖的联调任务。
    kind: str
    # 用户给出的任务要求。
    prompt: str
    # 当前执行状态。
    state: TaskState
    # 已经领取的次数。
    attempts: int
    # 崩溃恢复时允许的最大领取次数。
    max_attempts: int
    # 单次执行时间预算，单位为秒。
    timeout: int
    # 联调任务额外等待的秒数。
    delay: int
    # 当前执行者持有的租约标记，前台响应中不展示。
    lease: str | None
    # 完成后产生的纯文本报告。
    result: str | None
    # 失败或恢复原因。
    detail: str | None
    # 入队时刻。
    created_at: datetime

    @classmethod
    def from_row(cls, row: asyncpg.Record) -> "Task":
        """从数据库行构建状态快照。"""
        return cls(
            row["id"],
            row["scope"],
            row["kind"],
            row["prompt"],
            TaskState(row["state"]),
            row["attempts"],
            row["max_attempts"],
            row["timeout_seconds"],
            row["demo_delay"],
            row["lease_token"],
            row["result"],
            row["detail"],
            row["created_at"],
        )

    def public(self) -> dict:
        """返回同会话可展示的状态信息。"""
        return {
            "id": self.id,
            "kind": self.kind,
            "prompt": self.prompt,
            "state": self.state.value,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "result": self.result,
            "detail": self.detail,
            "created_at": self.created_at.isoformat(),
        }


class TaskStore:
    """在 PostgreSQL 中协调前台、独立执行器和同一任务的并发更新。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """使用应用已有的连接池。"""
        self.pool = pool

    async def _event(self, db: asyncpg.Connection, task: Task) -> None:
        """在任务状态事务内写入一条可追溯记录。"""
        await db.execute(
            "INSERT INTO kamten_task_events(task_id,state,attempt,detail) VALUES ($1,$2,$3,$4)",
            task.id,
            task.state.value,
            task.attempts,
            task.detail,
        )
        if task.state in FINAL_STATES and task.kind != "workshop":
            await db.execute(
                "INSERT INTO kamten_task_notices(task_id) VALUES ($1) ON CONFLICT DO NOTHING",
                task.id,
            )

    @asynccontextmanager
    async def _transaction(self, connection: asyncpg.Connection | None):
        """允许调用者与队列共享事务，保证工坊记录和任务同步落盘。"""
        if connection is not None:
            yield connection
            return
        async with self.pool.acquire() as db, db.transaction():
            yield db

    async def submit(
        self,
        scope: str,
        prompt: str,
        *,
        kind: str = "text",
        timeout: int = 60,
        delay: int = 0,
        max_attempts: int = 1,
        request_key: str | None = None,
        connection: asyncpg.Connection | None = None,
    ) -> Task:
        """验证任务参数并入队。重复请求编号返回原任务。"""
        prompt = prompt.strip()
        if not 1 <= len(prompt) <= 4000 or kind not in {"text", "demo", "workshop"}:
            raise ValueError("任务类型无效或说明超过 4000 字")
        if not 1 <= timeout <= 300 or not 1 <= max_attempts <= 3:
            raise ValueError("超时须在 1 到 300 秒之间，最多尝试 1 到 3 次")
        if not 0 <= delay <= 60 or (kind == "text" and delay):
            raise ValueError("仅演示或工坊任务可设置 0 到 60 秒等待时间")
        if request_key is not None and not 1 <= len(request_key) <= 160:
            raise ValueError("请求编号长度无效")
        async with self._transaction(connection) as db:
            await lock_session(db, scope)
            if request_key is not None:
                prior = await db.fetchrow(
                    "SELECT * FROM kamten_tasks WHERE scope=$1 AND request_key=$2",
                    scope,
                    request_key,
                )
                if prior is not None:
                    existing = Task.from_row(prior)
                    if (
                        existing.kind,
                        existing.prompt,
                        existing.timeout,
                        existing.delay,
                        existing.max_attempts,
                    ) != (kind, prompt, timeout, delay, max_attempts):
                        raise ValueError("请求编号已用于另一项任务")
                    return existing
            active = await db.fetchval(
                "SELECT count(*) FROM kamten_tasks WHERE scope=$1 AND state IN ('queued','running')",
                scope,
            )
            if active >= MAX_ACTIVE:
                raise ValueError("当前会话待处理任务已达到上限")
            row = await db.fetchrow(
                """
                INSERT INTO kamten_tasks(id,scope,prompt,kind,timeout_seconds,demo_delay,max_attempts,request_key)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING *
                """,
                new_id(),
                scope,
                prompt,
                kind,
                timeout,
                delay,
                max_attempts,
                request_key,
            )
            task = Task.from_row(row)
            await self._event(db, task)
            return task

    async def get(self, scope: str, key: str) -> Task | None:
        """按任务编号查询同一个会话的状态。"""
        row = await self.pool.fetchrow(
            "SELECT * FROM kamten_tasks WHERE scope=$1 AND id=$2", scope, key
        )
        return Task.from_row(row) if row else None

    async def recent(self, scope: str) -> tuple[Task, ...]:
        """返回当前会话最近 30 项任务。"""
        rows = await self.pool.fetch(
            "SELECT * FROM kamten_tasks WHERE scope=$1 ORDER BY created_at DESC,id LIMIT 30",
            scope,
        )
        return tuple(Task.from_row(row) for row in rows)

    async def events(self, scope: str, key: str) -> tuple[dict, ...]:
        """返回当前会话可以查看的完整状态顺序。"""
        rows = await self.pool.fetch(
            """
            SELECT e.state,e.attempt,e.detail,e.created_at FROM kamten_task_events e
            JOIN kamten_tasks t ON t.id=e.task_id WHERE t.scope=$1 AND t.id=$2 ORDER BY e.seq
            """,
            scope,
            key,
        )
        return tuple(
            {**dict(row), "created_at": row["created_at"].isoformat()} for row in rows
        )

    async def claim(self, lease_seconds: float) -> Task | None:
        """原子领取最早的排队任务，并为此次执行生成唯一租约。"""
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow(
                """
                WITH next_task AS (
                    SELECT id FROM kamten_tasks WHERE state='queued' ORDER BY queued_at,id
                    FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE kamten_tasks AS t SET state='running',attempts=attempts+1, lease_token=$1,
                    lease_until=now()+$2::double precision*interval '1 second',detail=NULL
                FROM next_task WHERE t.id=next_task.id RETURNING t.*
                """,
                new_id(),
                lease_seconds,
            )
            if row is None:
                return None
            task = Task.from_row(row)
            await self._event(db, task)
            return task

    async def renew(self, task: Task, lease_seconds: float) -> bool:
        """只有未过期的当前执行者才能延长租约。"""
        return (
            await self.pool.fetchval(
                """
            UPDATE kamten_tasks SET lease_until=now()+$3::double precision*interval '1 second'
            WHERE id=$1 AND lease_token=$2 AND state='running' AND lease_until>now() RETURNING TRUE
            """,
                task.id,
                task.lease,
                lease_seconds,
            )
            is True
        )

    async def finish(
        self,
        task: Task,
        state: TaskState,
        *,
        result: str | None = None,
        detail: str | None = None,
    ) -> bool:
        """仅允许仍持有租约的执行者提交一个终态。"""
        if state not in {TaskState.DONE, TaskState.FAILED, TaskState.TIMEOUT}:
            raise ValueError("执行器不能写入该状态")
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow(
                """
                UPDATE kamten_tasks SET state=$3,result=$4,detail=$5,lease_token=NULL,lease_until=NULL
                WHERE id=$1 AND lease_token=$2 AND state='running' AND lease_until>now() RETURNING *
                """,
                task.id,
                task.lease,
                state.value,
                result[:16000] if result else None,
                detail,
            )
            if row is None:
                return False
            await self._event(db, Task.from_row(row))
            return True

    async def cancel(
        self, scope: str, key: str, *, connection: asyncpg.Connection | None = None
    ) -> bool:
        """撤回排队或执行中的任务，并使执行者的旧租约立即失效。"""
        async with self._transaction(connection) as db:
            row = await db.fetchrow(
                """
                UPDATE kamten_tasks SET state='cancelled',lease_token=NULL,lease_until=NULL,detail='user_cancelled'
                WHERE scope=$1 AND id=$2 AND state IN ('queued','running') RETURNING *
                """,
                scope,
                key,
            )
            if row is None:
                return False
            await self._event(db, Task.from_row(row))
            return True

    async def recover(self) -> int:
        """回收过期租约。有预算的任务回到队尾，其他任务保留为中断。"""
        async with self.pool.acquire() as db, db.transaction():
            rows = await db.fetch("""
                WITH expired AS (
                    SELECT id FROM kamten_tasks WHERE state='running' AND lease_until<=now()
                    ORDER BY lease_until FOR UPDATE SKIP LOCKED LIMIT 32
                )
                UPDATE kamten_tasks AS t SET
                    state=CASE WHEN attempts<max_attempts THEN 'queued' ELSE 'interrupted' END,
                    lease_until=NULL,lease_token=NULL,detail='lease_expired',
                    queued_at=now()
                FROM expired WHERE t.id=expired.id RETURNING t.*
                """)
            for row in rows:
                await self._event(db, Task.from_row(row))
            return len(rows)

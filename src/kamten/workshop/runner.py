"""调度持久工坊运行，归档工作会话的报告和进度。"""

from datetime import timedelta

import asyncpg

from kamten.storage.postgres import lock_session
from kamten.tasks.store import FINAL_STATES, TaskState, TaskStore
from kamten.workshop.policy import AdmissionDenied, Trigger
from kamten.workshop.store import ACTIVE, Workshop


class Runner:
    """连接会话工坊和第六步的独立 worker。"""

    def __init__(self, workshop: Workshop, tasks: TaskStore) -> None:
        """绑定同一个数据库上的工坊和任务队列。"""
        self.workshop = workshop
        self.tasks = tasks
        self.pool = workshop.pool
        self._last_cleanup = None

    async def phase(self, db: asyncpg.Connection, key: str, name: str) -> None:
        """在状态事务内追加一个阶段。"""
        await db.execute(
            "INSERT INTO kamten_workshop_trace(run_id,phase,observed_at) VALUES ($1,$2,$3)",
            key,
            name,
            self.workshop.now(),
        )

    async def active(self, db: asyncpg.Connection, scope: str) -> asyncpg.Record | None:
        """在同会话锁下读取唯一未结束的运行。"""
        return await db.fetchrow(
            "SELECT * FROM kamten_workshop_runs WHERE scope=$1 AND state=ANY($2::text[])",
            scope,
            ACTIVE,
        )

    async def pause(self, db: asyncpg.Connection, run: asyncpg.Record) -> bool:
        """撤回本次执行租约，保留工坊编号以便恢复。"""
        if run["state"] == "paused":
            return True
        if run["task_id"] and not await self.tasks.cancel(
            "workshop:" + run["id"], run["task_id"], connection=db
        ):
            return False
        await db.execute(
            "UPDATE kamten_workshop_runs SET state='paused',task_id=NULL WHERE id=$1",
            run["id"],
        )
        await self.phase(db, run["id"], "paused")
        return True

    async def _archive(self, db: asyncpg.Connection, run: asyncpg.Record) -> bool:
        """从已结束的工作会话提取工坊结果，只归档一次。"""
        task = await db.fetchrow(
            "SELECT state, result, detail FROM kamten_tasks WHERE id=$1", run["task_id"]
        )
        if task is None or TaskState(task["state"]) not in FINAL_STATES:
            return False
        success = task["state"] == TaskState.DONE
        phase = "done" if success else "failed"
        await self.phase(db, run["id"], "reviewed" if success else task["state"])
        await db.execute(
            """UPDATE kamten_workshop_runs SET state=$2,report=$3,finished_at=$4,
               buffered=(SELECT count(*) FROM kamten_workshop_ingress WHERE run_id=$1)
               WHERE id=$1""",
            run["id"],
            phase,
            task["result"] if success else task["detail"],
            self.workshop.now(),
        )
        if success:
            await self.phase(db, run["id"], "archived")
        return True

    async def step(self, scope: str) -> None:
        """接续已有运行，处理暂停、派发和结束状态。"""
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            run = await self.active(db, scope)
            if run is None:
                return
            if run["task_id"] and await self._archive(db, run):
                return
            settings = await self.workshop._options(db, scope)
            if not settings.enabled or settings.paused:
                await self.pause(db, run)
                return
            if run["state"] == "queued" or await self.workshop._busy(
                db, scope, self.workshop.now()
            ):
                return
            generation = run["generation"] + 1
            task = await self.tasks.submit(
                "workshop:" + run["id"],
                run["prompt"],
                kind="workshop",
                delay=run["demo_seconds"],
                max_attempts=2,
                timeout=90,
                request_key=f"execution:{generation}",
                connection=db,
            )
            await self.phase(db, run["id"], "planned" if generation == 1 else "resumed")
            await db.execute(
                "UPDATE kamten_workshop_runs SET state='queued',task_id=$2,generation=$3 WHERE id=$1",
                run["id"],
                task.id,
                generation,
            )
            await self.phase(db, run["id"], "delegated")

    async def tick(self) -> None:
        """恢复已有工坊后申请启用时段的机会。"""
        now = self.workshop.now()
        if self._last_cleanup is None or now - self._last_cleanup >= timedelta(
            minutes=1
        ):
            await self.pool.execute(
                "DELETE FROM kamten_workshop_activity WHERE until_at <= $1", now
            )
            await self.pool.execute(
                """DELETE FROM kamten_workshop_ingress i WHERE i.created_at < $1
                   AND NOT EXISTS(SELECT 1 FROM kamten_workshop_runs r WHERE r.id=i.run_id AND r.finished_at IS NULL)""",
                now - timedelta(days=7),
            )
            self._last_cleanup = now
        current = await self.pool.fetch(
            "SELECT DISTINCT scope FROM kamten_workshop_runs WHERE state=ANY($1::text[])",
            ACTIVE,
        )
        for row in current:
            await self.step(row["scope"])
        scheduled = await self.pool.fetch(
            "SELECT scope FROM kamten_workshop_options WHERE enabled AND scheduled AND NOT paused"
        )
        for row in scheduled:
            try:
                await self.workshop.admit(row["scope"], Trigger.SCHEDULE)
            except AdmissionDenied:
                continue
            await self.step(row["scope"])

    async def cancel(self, scope: str, key: str) -> bool:
        """仅取消当前会话尚未结束的那一轮。"""
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            run = await self.active(db, scope)
            if run is None or run["id"] != key:
                return False
            if run["task_id"] and not await self.tasks.cancel(
                "workshop:" + key, run["task_id"], connection=db
            ):
                await self._archive(db, run)
                return False
            await db.execute(
                "UPDATE kamten_workshop_runs SET state='cancelled',finished_at=$2 WHERE id=$1",
                key,
                self.workshop.now(),
            )
            await self.phase(db, key, "cancelled")
            return True

    async def trace(self, scope: str, key: str) -> list[dict]:
        """只读取当前会话某一轮的工坊阶段和任务实际状态。"""
        phases = await self.pool.fetch(
            """SELECT t.phase,t.observed_at FROM kamten_workshop_trace t
               JOIN kamten_workshop_runs r ON r.id=t.run_id WHERE r.scope=$1 AND r.id=$2
               ORDER BY t.seq""",
            scope,
            key,
        )
        return [dict(row) for row in phases]

    async def acknowledge(self, scope: str, key: str) -> bool:
        """持久记录用户已经查看此轮的最终报告。"""
        return bool(
            await self.pool.fetchval(
                """UPDATE kamten_workshop_runs SET read_at=COALESCE(read_at,$3)
               WHERE scope=$1 AND id=$2 AND finished_at IS NOT NULL RETURNING TRUE""",
                scope,
                key,
                self.workshop.now(),
            )
        )

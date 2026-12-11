"""持久化工坊配置，按会话和全局配额接受后台运行。"""

from collections.abc import Callable
from dataclasses import astuple
from datetime import UTC, datetime, time, timedelta

import asyncpg

from kamten.application.conversation import new_id, utc_now
from kamten.storage.postgres import lock_session
from kamten.workshop.policy import AdmissionDenied, Policy, Settings, Trigger

CAPACITY_LOCK = 70616673
MAX_WORKSHOPS = 8
ACTIVE = ("waiting", "queued", "paused")


class Workshop:
    """用 PostgreSQL 保存准入决定与后续恢复所需的运行编号。"""

    def __init__(
        self, pool: asyncpg.Pool, *, now: Callable[[], datetime] = utc_now
    ) -> None:
        """绑定共享连接池和可替换的 UTC 时钟。"""
        self.pool = pool
        self.now = now

    async def _options(self, db, scope: str) -> Settings:
        """只读取当前会话的工坊选项。"""
        row = await db.fetchrow(
            "SELECT * FROM kamten_workshop_options WHERE scope=$1", scope
        )
        if row is None:
            return Settings()
        config = dict(row)
        del config["scope"]
        config["policy"] = Policy(config["policy"])
        return Settings(**config)

    async def settings(self, scope: str) -> Settings:
        """返回可在工作台展示的设置和值。"""
        return await self._options(self.pool, scope)

    async def configure(self, scope: str, settings: Settings) -> None:
        """保存用户对会话的授权、策略和配额。"""
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            await db.execute(
                """
                INSERT INTO kamten_workshop_options
                    (scope,enabled,paused,scheduled,events,policy,start_hour,end_hour,cooldown,daily_limit,prompt,demo_seconds)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                ON CONFLICT (scope) DO UPDATE SET
                    enabled=EXCLUDED.enabled,paused=EXCLUDED.paused,scheduled=EXCLUDED.scheduled,
                    events=EXCLUDED.events,policy=EXCLUDED.policy,start_hour=EXCLUDED.start_hour,
                    end_hour=EXCLUDED.end_hour,cooldown=EXCLUDED.cooldown,
                    daily_limit=EXCLUDED.daily_limit,prompt=EXCLUDED.prompt,demo_seconds=EXCLUDED.demo_seconds
                """,
                scope,
                *astuple(settings),
            )

    async def _busy(self, db: asyncpg.Connection, scope: str, now: datetime) -> bool:
        """为会话忙闲判定提供统一入口。"""
        return await db.fetchval(
            "SELECT EXISTS(SELECT 1 FROM kamten_workshop_activity WHERE scope=$1 AND until_at>$2)",
            scope,
            now,
        )

    async def begin_activity(self, scope: str, ticket: str) -> None:
        """记录前台占用，异常退出后由到期时间解除占用。"""
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            now = self.now()
            await db.execute(
                "DELETE FROM kamten_workshop_activity WHERE scope=$1 AND until_at <= $2",
                scope,
                now,
            )
            await db.execute(
                "INSERT INTO kamten_workshop_activity VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
                scope,
                ticket,
                now + timedelta(minutes=5),
            )

    async def finish_activity(self, scope: str, ticket: str) -> None:
        """结束指定前台请求，其他并发请求继续占用会话。"""
        await self.pool.execute(
            "DELETE FROM kamten_workshop_activity WHERE scope=$1 AND ticket=$2",
            scope,
            ticket,
        )

    async def admit(
        self,
        scope: str,
        trigger: Trigger,
        key: str | None = None,
        prompt: str | None = None,
        *,
        watched_repo: str | None = None,
    ) -> dict:
        """原子校验时段、授权与配额，相同触发请求返回原运行。"""
        if key is not None and not 1 <= len(key) <= 120:
            raise ValueError("触发编号长度无效")
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock($1::bigint)", CAPACITY_LOCK)
            await lock_session(db, scope)
            now = self.now().astimezone(UTC)
            settings = await self._options(db, scope)
            request_key = (
                settings.schedule_key(now) if trigger is Trigger.SCHEDULE else key
            )
            if request_key is None:
                raise ValueError("触发需要可重试的请求编号")
            prior = await db.fetchrow(
                "SELECT * FROM kamten_workshop_runs WHERE scope=$1 AND trigger=$2 AND request_key=$3",
                scope,
                trigger.value,
                request_key,
            )
            if prior is not None:
                if (
                    trigger is Trigger.MANUAL
                    and prompt is not None
                    and prior["prompt"] != prompt.strip()
                ):
                    raise ValueError("相同请求编号不能用于不同工作说明")
                return dict(prior)
            if not settings.enabled or settings.paused:
                raise AdmissionDenied("当前会话工坊未启用或已暂停")
            if trigger is Trigger.SCHEDULE and not settings.scheduled:
                raise AdmissionDenied("当前会话未启用时段触发")
            if trigger is Trigger.EVENT and not settings.events:
                raise AdmissionDenied("当前会话未启用事件触发")
            if watched_repo is not None and not await db.fetchval(
                "SELECT EXISTS(SELECT 1 FROM kamten_workshop_watch WHERE scope=$1 AND repo=$2)",
                scope,
                watched_repo,
            ):
                raise AdmissionDenied("该仓库监控已经停止")
            if not settings.allowed_at(now):
                raise AdmissionDenied("当前处于工坊时段之外")
            if await self._busy(db, scope, now):
                raise AdmissionDenied("当前会话正在处理前台消息")
            active = await db.fetchrow(
                """SELECT count(*) AS total, count(*) FILTER (WHERE scope=$1) AS own
                   FROM kamten_workshop_runs WHERE state=ANY($2::text[])""",
                scope,
                ACTIVE,
            )
            if active["own"] or active["total"] >= MAX_WORKSHOPS:
                raise AdmissionDenied("当前工坊并发已满")
            day = datetime.combine(now.date(), time.min, UTC)
            recent = await db.fetchrow(
                """SELECT max(created_at) AS latest, count(*) FILTER (WHERE created_at >= $2) AS today
                   FROM kamten_workshop_runs WHERE scope=$1""",
                scope,
                day,
            )
            if recent["latest"] is not None and now < recent["latest"] + timedelta(
                seconds=settings.cooldown
            ):
                raise AdmissionDenied("工坊仍在冷却中")
            if recent["today"] >= settings.daily_limit:
                raise AdmissionDenied("当前会话已用完今日工坊配额")
            body = (settings.prompt if prompt is None else prompt).strip()
            if not 1 <= len(body) <= 2000:
                raise ValueError("工作说明须为 1 至 2000 字")
            row = await db.fetchrow(
                """INSERT INTO kamten_workshop_runs
                   (id,scope,trigger,request_key,prompt,demo_seconds,state,created_at)
                   VALUES ($1,$2,$3,$4,$5,$6,'waiting',$7) RETURNING *""",
                new_id(),
                scope,
                trigger.value,
                request_key,
                body,
                settings.demo_seconds,
                now,
            )
            return dict(row)

    async def recent(self, scope: str) -> list[dict]:
        """查询当前会话最近三十轮工坊运行。"""
        rows = await self.pool.fetch(
            """SELECT r.*, t.state AS task_state
               FROM kamten_workshop_runs r LEFT JOIN kamten_tasks t ON t.id=r.task_id
               WHERE r.scope=$1 ORDER BY r.created_at DESC,r.id DESC LIMIT 30""",
            scope,
        )
        return [dict(row) for row in rows]

"""保存外部事件、待通知卡片和读取游标。"""

import hashlib
from datetime import UTC, datetime, timedelta

import asyncpg

from kamten.application.conversation import new_id
from kamten.storage.postgres import lock_session
from kamten.workshop.github import Event, GitHub, SourceUnavailable, repository
from kamten.workshop.policy import AdmissionDenied, Trigger
from kamten.workshop.runner import Runner

FIXTURES = {
    "github": ("github_demo", "demo/workshop", "demo-push-1", "演示仓库有一次提交推送"),
    "qzone": (
        "qzone_demo",
        "demo-account",
        "demo-status-1",
        "模拟 QQ 空间有一条新动态",
    ),
}
FIXTURE_TIME = datetime(2026, 1, 3, 10, tzinfo=UTC)


class Events:
    """在同一会话内持久去重，并将有权限的事件转为工坊触发。"""

    def __init__(self, runner: Runner, github: GitHub) -> None:
        """共享工坊连接、时钟和授权来源。"""
        self.runner = runner
        self.github = github
        self.pool = runner.pool

    async def watch(self, scope: str, repo: str) -> None:
        """仅登记启动配置明确授权的仓库。"""
        name = repository(repo)
        if name not in self.github.allowed:
            raise ValueError("仓库未在本地授权清单中")
        await self.pool.execute(
            "INSERT INTO kamten_workshop_watch(scope,repo,next_poll) VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
            scope,
            name,
            self.runner.workshop.now(),
        )

    async def unwatch(self, scope: str, repo: str) -> None:
        """停止此会话的轮询，保留已经接收的通知。"""
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            await db.execute(
                "DELETE FROM kamten_workshop_watch WHERE scope=$1 AND repo=$2",
                scope,
                repository(repo),
            )

    async def _insert(
        self, db: asyncpg.Connection, scope: str, source: str, target: str, event: Event
    ) -> bool:
        """按平台、目标和事件编号原子去重。"""
        return bool(
            await db.fetchval(
                """INSERT INTO kamten_workshop_events(scope,source,target,event_id,summary,created_at)
               VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING RETURNING TRUE""",
                scope,
                source,
                target,
                event.id,
                event.summary,
                event.created_at,
            )
        )

    async def fixture(self, scope: str, source: str) -> bool:
        """重放固定夹具，不访问 GitHub 或 QQ 账号。"""
        provider, target, key, summary = FIXTURES[source]
        async with self.pool.acquire() as db, db.transaction():
            return await self._insert(
                db, scope, provider, target, Event(key, summary, FIXTURE_TIME)
            )

    async def snapshot(self, scope: str) -> dict:
        """列出已授权观察目标和本会话的事件卡片。"""
        watches = await self.pool.fetch(
            "SELECT repo,next_poll,error FROM kamten_workshop_watch WHERE scope=$1 ORDER BY repo",
            scope,
        )
        rows = await self.pool.fetch(
            """SELECT source,target,event_id,summary,created_at,read_at,run_id FROM kamten_workshop_events
               WHERE scope=$1 ORDER BY (read_at IS NULL) DESC,created_at DESC,event_id LIMIT 100""",
            scope,
        )
        return {
            "watches": [dict(row) for row in watches],
            "allowed": sorted(self.github.allowed),
            "events": [dict(row) for row in rows],
        }

    async def read(self, scope: str, source: str, target: str, key: str) -> bool:
        """仅确认本会话内匹配到的通知。"""
        return bool(
            await self.pool.fetchval(
                """UPDATE kamten_workshop_events SET read_at=COALESCE(read_at,$5)
               WHERE scope=$1 AND source=$2 AND target=$3 AND event_id=$4 RETURNING TRUE""",
                scope,
                source,
                target,
                key,
                self.runner.workshop.now(),
            )
        )

    async def poll_one(self) -> None:
        """用有时限的轮询票据领取一个仓库，成批保存事件和游标。"""
        if not self.github.allowed:
            return
        now = self.runner.workshop.now()
        ticket = new_id()
        row = await self.pool.fetchrow(
            """WITH due AS (
                 SELECT scope,repo FROM kamten_workshop_watch WHERE next_poll<=$1 AND repo=ANY($2::text[])
                 ORDER BY next_poll FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE kamten_workshop_watch w SET ticket=$3,next_poll=$4 FROM due
               WHERE w.scope=due.scope AND w.repo=due.repo RETURNING w.*""",
            now,
            list(self.github.allowed),
            ticket,
            now + timedelta(seconds=90),
        )
        if row is None:
            return
        try:
            update = await self.github.poll(row["repo"], row["etag"])
        except SourceUnavailable as exc:
            await self.pool.execute(
                """UPDATE kamten_workshop_watch SET error=$4,ticket=NULL,next_poll=$5
                   WHERE scope=$1 AND repo=$2 AND ticket=$3""",
                row["scope"],
                row["repo"],
                ticket,
                str(exc),
                self.runner.workshop.now() + timedelta(minutes=2),
            )
            return
        async with self.pool.acquire() as db, db.transaction():
            live = await db.fetchval(
                """SELECT TRUE FROM kamten_workshop_watch
                   WHERE scope=$1 AND repo=$2 AND ticket=$3 FOR UPDATE""",
                row["scope"],
                row["repo"],
                ticket,
            )
            if not live:
                return
            for event in update.events:
                await self._insert(db, row["scope"], "github", row["repo"], event)
            await db.execute(
                """UPDATE kamten_workshop_watch SET etag=$3,next_poll=$4,error=NULL,ticket=NULL
                   WHERE scope=$1 AND repo=$2""",
                row["scope"],
                row["repo"],
                update.etag,
                self.runner.workshop.now() + timedelta(seconds=update.interval),
            )

    async def dispatch(self) -> None:
        """启用事件策略后尝试逐会话派发，重启仍使用原事件编号。"""
        candidates = await self.pool.fetch(
            """SELECT DISTINCT ON (e.scope) e.* FROM kamten_workshop_events e
               JOIN kamten_workshop_options o ON o.scope=e.scope
               WHERE e.run_id IS NULL AND o.enabled AND o.events AND NOT o.paused
                 AND (e.source <> 'github' OR (
                    e.target=ANY($1::text[]) AND EXISTS(
                        SELECT 1 FROM kamten_workshop_watch w WHERE w.scope=e.scope AND w.repo=e.target
                    )
                 ))
               ORDER BY e.scope,e.created_at,e.event_id""",
            list(self.github.allowed),
        )
        for row in candidates:
            identity = "\0".join((row["source"], row["target"], row["event_id"]))
            key = hashlib.sha256(identity.encode()).hexdigest()
            settings = await self.runner.workshop.settings(row["scope"])
            body = settings.prompt[:1600] + "\n事件 · " + row["summary"]
            try:
                run = await self.runner.workshop.admit(
                    row["scope"],
                    Trigger.EVENT,
                    key,
                    body,
                    watched_repo=row["target"] if row["source"] == "github" else None,
                )
            except AdmissionDenied:
                continue
            await self.pool.execute(
                """UPDATE kamten_workshop_events SET run_id=$5
                   WHERE scope=$1 AND source=$2 AND target=$3 AND event_id=$4 AND run_id IS NULL""",
                row["scope"],
                row["source"],
                row["target"],
                row["event_id"],
                run["id"],
            )

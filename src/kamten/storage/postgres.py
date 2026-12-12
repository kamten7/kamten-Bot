"""管理 PostgreSQL 连接、数据库迁移与会话历史。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from kamten.application.conversation import Message, Role

RECENT_MESSAGES = 48
MIGRATIONS = (
    """
    CREATE EXTENSION IF NOT EXISTS vector;
    CREATE TABLE kamten_messages (
        seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        session_id text NOT NULL,
        message_id text NOT NULL,
        role text NOT NULL CHECK (role IN ('user', 'assistant')),
        content text NOT NULL,
        created_at timestamptz NOT NULL,
        UNIQUE (session_id, message_id)
    );
    CREATE INDEX kamten_messages_session_seq ON kamten_messages (session_id, seq DESC);
    """,
    """
    CREATE TABLE kamten_memories (
        id text PRIMARY KEY,
        session_id text NOT NULL,
        kind text NOT NULL CHECK (kind IN ('note', 'diary')),
        content text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        start_seq bigint,
        end_seq bigint,
        source_ids text[] NOT NULL DEFAULT '{}',
        UNIQUE (session_id, end_seq),
        CHECK ((kind = 'note' AND start_seq IS NULL AND end_seq IS NULL)
            OR (kind = 'diary' AND start_seq IS NOT NULL AND end_seq IS NOT NULL))
    );
    CREATE INDEX kamten_memories_scope ON kamten_memories (session_id, kind, created_at DESC);
    CREATE TABLE kamten_memory_versions (session_id text PRIMARY KEY, token text NOT NULL);
    """,
    """
    ALTER TABLE kamten_memories ADD COLUMN search_terms text;
    ALTER TABLE kamten_memories ADD COLUMN embedding vector;
    ALTER TABLE kamten_memories ADD COLUMN embedding_model text;
    CREATE INDEX kamten_memories_terms ON kamten_memories USING gin (to_tsvector('simple', search_terms));
    """,
    """
    CREATE TABLE kamten_energy (
        session_id text PRIMARY KEY,
        charge double precision NOT NULL CHECK (charge BETWEEN 0 AND 1),
        updated_at timestamptz NOT NULL,
        last_proactive_at timestamptz
    );
    """,
    """
    CREATE TABLE kamten_web_threads (
        id text PRIMARY KEY, title text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
    );
    """,
    """
    CREATE TABLE kamten_tasks (
        id text PRIMARY KEY, scope text NOT NULL, prompt text NOT NULL, kind text NOT NULL,
        state text NOT NULL DEFAULT 'queued' CHECK (state IN
            ('queued','running','done','failed','timeout','cancelled','interrupted')),
        attempts int NOT NULL DEFAULT 0, max_attempts int NOT NULL,
        timeout_seconds int NOT NULL, demo_delay int NOT NULL DEFAULT 0,
        lease_token text, lease_until timestamptz, result text, detail text, request_key text,
        created_at timestamptz NOT NULL DEFAULT now(),
        queued_at timestamptz NOT NULL DEFAULT now(), UNIQUE(scope,request_key),
        CHECK ((state='running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL))
    );
    CREATE INDEX kamten_tasks_queue ON kamten_tasks(queued_at,id) WHERE state='queued';
    CREATE INDEX kamten_tasks_scope ON kamten_tasks(scope,created_at DESC);
    CREATE TABLE kamten_task_events (
        seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        task_id text NOT NULL REFERENCES kamten_tasks(id) ON DELETE CASCADE,
        state text NOT NULL, attempt int NOT NULL, detail text,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX kamten_task_events_id ON kamten_task_events(task_id,seq);
    """,
    """
    CREATE TABLE kamten_task_notices (
        task_id text PRIMARY KEY REFERENCES kamten_tasks(id) ON DELETE CASCADE,
        state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','sending','sent','unknown','rejected')),
        attempts integer NOT NULL DEFAULT 0, token text, lease_until timestamptz, echo text,
        created_at timestamptz NOT NULL DEFAULT now(), available_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX kamten_task_notices_due ON kamten_task_notices(available_at,task_id) WHERE state='pending';
    INSERT INTO kamten_task_notices(task_id)
        SELECT id FROM kamten_tasks WHERE state IN ('done','failed','timeout','cancelled','interrupted');
    """,
    """
    CREATE TABLE kamten_workshop_options (
        scope text PRIMARY KEY, enabled boolean NOT NULL, paused boolean NOT NULL,
        scheduled boolean NOT NULL, events boolean NOT NULL, policy text NOT NULL,
        start_hour int NOT NULL, end_hour int NOT NULL, cooldown int NOT NULL,
        daily_limit int NOT NULL, prompt text NOT NULL, demo_seconds int NOT NULL
    );
    CREATE TABLE kamten_workshop_runs (
        id text PRIMARY KEY, scope text NOT NULL, trigger text NOT NULL,
        request_key text NOT NULL, prompt text NOT NULL, demo_seconds int NOT NULL,
        state text NOT NULL CHECK (state IN ('waiting','queued','paused','done','failed','cancelled')),
        created_at timestamptz NOT NULL, UNIQUE(scope,trigger,request_key)
    );
    CREATE TABLE kamten_workshop_activity (
        scope text NOT NULL, ticket text NOT NULL, until_at timestamptz NOT NULL,
        PRIMARY KEY(scope,ticket)
    );
    CREATE UNIQUE INDEX kamten_workshop_one_active ON kamten_workshop_runs(scope)
        WHERE state IN ('waiting','queued','paused');
    CREATE INDEX kamten_workshop_runs_scope ON kamten_workshop_runs(scope,created_at DESC);
    """,
    """
    ALTER TABLE kamten_workshop_runs
        ADD COLUMN task_id text REFERENCES kamten_tasks(id) ON DELETE SET NULL,
        ADD COLUMN generation int NOT NULL DEFAULT 0,
        ADD COLUMN report text,
        ADD COLUMN finished_at timestamptz,
        ADD COLUMN read_at timestamptz;
    CREATE TABLE kamten_workshop_trace (
        seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        run_id text NOT NULL REFERENCES kamten_workshop_runs(id) ON DELETE CASCADE,
        phase text NOT NULL, observed_at timestamptz NOT NULL
    );
    CREATE INDEX kamten_workshop_trace_run ON kamten_workshop_trace(run_id,seq);
    """,
    """
    ALTER TABLE kamten_workshop_runs ADD COLUMN buffered int NOT NULL DEFAULT 0;
    CREATE TABLE kamten_workshop_ingress (
        scope text NOT NULL, request_key text NOT NULL, message_id text NOT NULL,
        fingerprint text NOT NULL, ticket text, response jsonb,
        run_id text REFERENCES kamten_workshop_runs(id) ON DELETE SET NULL,
        created_at timestamptz NOT NULL,
        PRIMARY KEY(scope,request_key)
    );
    CREATE INDEX kamten_workshop_ingress_run ON kamten_workshop_ingress(run_id);
    CREATE INDEX kamten_workshop_ingress_age ON kamten_workshop_ingress(created_at);
    """,
    """
    CREATE TABLE kamten_workshop_watch (
        scope text NOT NULL, repo text NOT NULL, etag text, next_poll timestamptz NOT NULL,
        ticket text, error text, PRIMARY KEY(scope,repo)
    );
    CREATE TABLE kamten_workshop_events (
        scope text NOT NULL, source text NOT NULL, target text NOT NULL,
        event_id text NOT NULL, summary text NOT NULL, created_at timestamptz NOT NULL,
        read_at timestamptz, run_id text REFERENCES kamten_workshop_runs(id) ON DELETE SET NULL,
        PRIMARY KEY(scope,source,target,event_id)
    );
    CREATE INDEX kamten_workshop_events_scope ON kamten_workshop_events(scope,created_at DESC);
    CREATE TABLE kamten_qzone_queue (
        scope text NOT NULL, id text PRIMARY KEY, request_key text NOT NULL, body text NOT NULL,
        simulate_failure boolean NOT NULL, created_at timestamptz NOT NULL,
        state text NOT NULL CHECK(state IN ('draft','ready','sending','failed','published','cancelled')),
        attempts int NOT NULL DEFAULT 0, ticket text, lease_until timestamptz,
        receipt text, error text, UNIQUE(scope,request_key)
    );
    CREATE TABLE kamten_qzone_demo_receipts (
        id text PRIMARY KEY, account text NOT NULL, body text NOT NULL
    );
    """,
    """
    CREATE TABLE kamten_turn_trace (
        seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        scope text NOT NULL, turn_id text NOT NULL, phase text NOT NULL, status text,
        detail jsonb NOT NULL DEFAULT '{}'::jsonb, created_at timestamptz NOT NULL
    );
    CREATE INDEX kamten_turn_trace_scope ON kamten_turn_trace(scope,seq DESC);
    CREATE INDEX kamten_turn_trace_age ON kamten_turn_trace(created_at);
    CREATE TABLE kamten_debug_exports (
        digest text PRIMARY KEY, scope text NOT NULL, created_at timestamptz NOT NULL
    );
    CREATE INDEX kamten_debug_exports_scope ON kamten_debug_exports(scope,created_at DESC);
    CREATE TABLE kamten_debug_feedback (
        id text PRIMARY KEY, digest text NOT NULL, scope text NOT NULL,
        note text NOT NULL, created_at timestamptz NOT NULL
    );
    CREATE INDEX kamten_debug_feedback_scope ON kamten_debug_feedback(scope,created_at DESC);
    """,
    # 记忆、版本和精力改按主体保存：网页和命令行共享 owner，QQ 保持各自范围。
    # 旧数据按范围前缀迁移，origin 记录记忆来自哪次会话，摘要按会话续接。
    """
    ALTER TABLE kamten_memories RENAME COLUMN session_id TO subject;
    ALTER TABLE kamten_memories ADD COLUMN origin text;
    UPDATE kamten_memories SET subject='owner' WHERE subject NOT LIKE 'qq:%';

    ALTER TABLE kamten_memory_versions RENAME COLUMN session_id TO subject;
    DELETE FROM kamten_memory_versions WHERE subject NOT LIKE 'qq:%';
    INSERT INTO kamten_memory_versions(subject,token)
        SELECT 'owner', md5(random()::text || clock_timestamp()::text)
        WHERE EXISTS (SELECT 1 FROM kamten_memories WHERE subject='owner');

    DELETE FROM kamten_energy WHERE session_id NOT LIKE 'qq:%';
    ALTER TABLE kamten_energy RENAME COLUMN session_id TO subject;
    """,
)


class StorageError(Exception):
    """表示数据服务当前无法使用，错误消息不包含连接凭据。"""


async def migrate(pool: asyncpg.Pool) -> None:
    """按顺序应用尚未执行的数据库迁移。"""
    async with pool.acquire() as connection, connection.transaction():
        # 多个进程启动时，只有一个进程可以检查并更新数据库结构。
        await connection.execute("SELECT pg_advisory_xact_lock(70616654)")
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS kamten_schema (version integer PRIMARY KEY)"
        )
        versions = {
            row["version"]
            for row in await connection.fetch("SELECT version FROM kamten_schema")
        }
        for version, sql in enumerate(MIGRATIONS, start=1):
            if version not in versions:
                await connection.execute(sql)
                await connection.execute(
                    "INSERT INTO kamten_schema VALUES ($1)", version
                )


@asynccontextmanager
async def open_postgres(url: str | None) -> AsyncIterator[asyncpg.Pool | None]:
    """打开并迁移数据库，离线模式返回 None。离开时关闭所有连接。"""
    if url is None:
        yield None
        return
    try:
        async with asyncpg.create_pool(
            url, min_size=1, max_size=5, timeout=5, command_timeout=8
        ) as pool:
            await migrate(pool)
            yield pool
    except (
        asyncpg.PostgresError,
        OSError,
        TimeoutError,
        asyncpg.InterfaceError,
    ) as exc:
        raise StorageError("PostgreSQL 连接或操作失败，请检查容器与本地配置") from exc


async def lock_session(connection: asyncpg.Connection, session_id: str) -> None:
    """按稳定键串行化写入、摘要和删除事务。

    键可以是会话范围（消息、任务、工坊）或主体标识（记忆、精力），只要同一类
    数据用同一个键，就能避免并发写的相互覆盖。
    """
    await connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", session_id
    )


class PostgresStore:
    """按会话持久化消息，为模型提供有限长度的近期历史。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """使用运行时共享的连接池访问数据。"""
        self._pool = pool

    async def load(self, session_id: str) -> tuple[Message, ...]:
        """返回指定会话最近的消息，并恢复原来的时间顺序。"""
        rows = await self._pool.fetch(
            """
            SELECT message_id, role, content, created_at
            FROM kamten_messages WHERE session_id = $1
            ORDER BY seq DESC LIMIT $2
            """,
            session_id,
            RECENT_MESSAGES,
        )
        return tuple(
            Message(
                row["message_id"], Role(row["role"]), row["content"], row["created_at"]
            )
            for row in reversed(rows)
        )

    async def append(self, session_id: str, messages: tuple[Message, ...]) -> None:
        """在同一事务中保存一轮对话，重复消息编号保留原记录。"""
        async with self._pool.acquire() as connection, connection.transaction():
            await lock_session(connection, session_id)
            await connection.executemany(
                """
                INSERT INTO kamten_messages (session_id, message_id, role, content, created_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (session_id, message_id) DO NOTHING
                """,
                [
                    (
                        session_id,
                        message.id,
                        message.role.value,
                        message.text,
                        message.created_at,
                    )
                    for message in messages
                ],
            )

            await connection.execute(
                """
                DELETE FROM kamten_messages WHERE session_id=$1 AND seq < (
                    SELECT seq FROM kamten_messages WHERE session_id=$1
                    ORDER BY seq DESC OFFSET 4999 LIMIT 1
                )
                """,
                session_id,
            )


async def check_postgres(url: str) -> None:
    """验证数据库连通性和 pgvector 扩展，并限制检查时间。"""
    async with asyncio.timeout(10):
        async with open_postgres(url) as pool:
            await pool.fetchval("SELECT 'vector'::regtype::text")

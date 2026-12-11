"""在显式确认后通过可替换适配器处理待发布动态。"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

import asyncpg

from kamten.application.conversation import new_id, utc_now
from kamten.storage.postgres import lock_session


class PublishRejected(Exception):
    """适配器确认本次没有发布，可以按相同编号重试。"""


class Publisher(Protocol):
    """约定适配器应以发布编号作为幂等键。"""

    async def publish(self, key: str, body: str) -> str:
        """成功后返回稳定回执。"""
        ...


class DemoPublisher:
    """使用本地模拟账号验收发布、重试和去重。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """在模拟渠道保留独立的送达记录。"""
        self.pool = pool

    async def publish(self, key: str, body: str) -> str:
        """模拟平台对同一发布编号只创建一次动态。"""
        await self.pool.execute(
            """INSERT INTO kamten_qzone_demo_receipts(id,account,body) VALUES ($1,'demo-account',$2)
               ON CONFLICT DO NOTHING""",
            key,
            body,
        )
        return "demo:" + key


class Publications:
    """管理可预览、确认、取消和失败后重试的持久队列。"""

    def __init__(
        self,
        pool: asyncpg.Pool,
        publisher: Publisher,
        *,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        """绑定发布适配器和可替换时钟。"""
        self.pool = pool
        self.publisher = publisher
        self.now = now

    async def draft(self, scope: str, key: str, body: str, fail_once: bool) -> dict:
        """创建不可自动发送的草稿，相同请求返回原草稿。"""
        body = body.strip()
        if not 1 <= len(body) <= 1000 or not 1 <= len(key) <= 120:
            raise ValueError("动态须为 1 至 1000 字，且请求编号有效")
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            previous = await db.fetchrow(
                "SELECT id,body,state,simulate_failure FROM kamten_qzone_queue WHERE scope=$1 AND request_key=$2",
                scope,
                key,
            )
            if previous is not None:
                if (
                    previous["body"] != body
                    or previous["simulate_failure"] != fail_once
                ):
                    raise ValueError("相同请求编号不能用于不同发布内容")
                return {"id": previous["id"], "body": body, "state": previous["state"]}
            waiting = await db.fetchval(
                """SELECT count(*) FROM kamten_qzone_queue
                   WHERE scope=$1 AND state IN ('draft','ready','sending','failed')""",
                scope,
            )
            if waiting >= 20:
                raise ValueError("当前会话待发布动态已达上限")
            row = await db.fetchrow(
                """INSERT INTO kamten_qzone_queue(scope,id,request_key,body,simulate_failure,created_at,state)
                   VALUES ($1,$2,$3,$4,$5,$6,'draft') RETURNING id,body,state""",
                scope,
                new_id(),
                key,
                body,
                fail_once,
                self.now(),
            )
            return dict(row)

    async def change(self, scope: str, key: str, action: str) -> bool:
        """只允许通过明确动作离开草稿、失败或待发送状态。"""
        actions = {
            "confirm": (["draft"], "ready"),
            "retry": (["failed"], "ready"),
            "cancel": (["draft", "failed", "ready"], "cancelled"),
        }
        prior, target = actions[action]
        return bool(
            await self.pool.fetchval(
                """UPDATE kamten_qzone_queue SET state=$3,error=NULL
               WHERE scope=$1 AND id=$2 AND state=ANY($4::text[]) RETURNING TRUE""",
                scope,
                key,
                target,
                prior,
            )
        )

    async def recent(self, scope: str) -> list[dict]:
        """返回当前会话最近的草稿、发布状态和回执。"""
        rows = await self.pool.fetch(
            """SELECT id,body,state,attempts,receipt,error,created_at FROM kamten_qzone_queue
               WHERE scope=$1 ORDER BY created_at DESC,id LIMIT 30""",
            scope,
        )
        return [dict(row) for row in rows]

    async def drain_one(self) -> None:
        """领取用户已确认的动态，避免并发发送和中断后重复。"""
        now, ticket = self.now(), new_id()
        row = await self.pool.fetchrow(
            """WITH eligible AS (
                 SELECT id FROM kamten_qzone_queue
                 WHERE state='ready' OR (state='sending' AND lease_until<=$1)
                 ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE kamten_qzone_queue q SET state='sending',attempts=attempts+1,
                      ticket=$2,lease_until=$3 FROM eligible WHERE q.id=eligible.id RETURNING q.*""",
            now,
            ticket,
            now + timedelta(seconds=30),
        )
        if row is None:
            return
        try:
            if row["simulate_failure"] and row["attempts"] == 1:
                raise PublishRejected("模拟渠道暂时不可用")
            receipt = await self.publisher.publish(row["id"], row["body"])
        except PublishRejected:
            status, receipt, error = "failed", None, "模拟渠道未发布，可以重试"
        else:
            status, error = "published", None
        await self.pool.execute(
            """UPDATE kamten_qzone_queue SET state=$3,receipt=$4,error=$5,ticket=NULL,lease_until=NULL
               WHERE id=$1 AND ticket=$2 AND state='sending'""",
            row["id"],
            ticket,
            status,
            receipt,
            error,
        )

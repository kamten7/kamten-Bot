"""协调前台发言、工坊暂停和可重试的回复记录。"""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

from kamten.application.conversation import new_id
from kamten.storage.postgres import lock_session
from kamten.workshop.policy import AdmissionDenied, Policy
from kamten.workshop.runner import Runner


@dataclass(frozen=True, slots=True)
class Receipt:
    """一次前台请求的持久消息编号与可复用结果。"""

    # 按请求键固定，重试继续关联同一对消息。
    message_id: str
    # 本次处理独有的租约标记，命中缓存时为空。
    ticket: str | None
    # 已完成的 HTTP 响应。
    cached: dict | None = None
    # 历史已写入但进程未保存响应时恢复的助手消息。
    recovered: dict | None = None


class Foreground:
    """在同一个会话锁下登记前台处理和协调工坊策略。"""

    def __init__(self, runner: Runner) -> None:
        """复用工坊的连接池、时间和暂停操作。"""
        self.runner = runner
        self.workshop = runner.workshop
        self.pool = runner.pool

    @asynccontextmanager
    async def request(self, scope: str, key: str, fingerprint: str):
        """确保前台请求无论成功、失败或取消都释放占用。"""
        receipt = await self._claim(scope, key, fingerprint)
        try:
            yield receipt
        finally:
            if receipt.ticket:
                await self.workshop.finish_activity(scope, receipt.ticket)

    async def _claim(self, scope: str, key: str, fingerprint: str) -> Receipt:
        """对重复请求复用结果，对首个请求应用消息策略。"""
        ticket = new_id()
        now = self.workshop.now()
        async with self.pool.acquire() as db, db.transaction():
            await lock_session(db, scope)
            row = await db.fetchrow(
                "SELECT * FROM kamten_workshop_ingress WHERE scope=$1 AND request_key=$2",
                scope,
                key,
            )
            recovered = None
            if row is not None:
                if row["fingerprint"] != fingerprint:
                    raise ValueError("同一请求编号不能发送不同内容")
                if row["response"] is not None:
                    return Receipt(
                        row["message_id"], None, cached=json.loads(row["response"])
                    )
                if row["ticket"] is not None and await db.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM kamten_workshop_activity WHERE scope=$1 AND ticket=$2 AND until_at>$3)",
                    scope,
                    row["ticket"],
                    now,
                ):
                    raise AdmissionDenied("这条消息正在处理，请稍后重试")
                message_id = row["message_id"]
                saved = await db.fetchrow(
                    "SELECT message_id AS id, role, content AS text FROM kamten_messages WHERE session_id=$1 AND message_id=$2",
                    scope,
                    message_id + ":assistant",
                )
                recovered = dict(saved) if saved is not None else None
                await db.execute(
                    "UPDATE kamten_workshop_ingress SET ticket=$3 WHERE scope=$1 AND request_key=$2",
                    scope,
                    key,
                    ticket,
                )
            else:
                active = await self.runner.active(db, scope)
                policy = (await self.workshop._options(db, scope)).policy
                buffered = active["id"] if active and policy is Policy.BUFFER else None
                if active and policy is Policy.PAUSE:
                    await self.runner.pause(db, active)
                message_id = new_id()
                await db.execute(
                    """INSERT INTO kamten_workshop_ingress
                       (scope,request_key,message_id,fingerprint,ticket,run_id,created_at)
                       VALUES ($1,$2,$3,$4,$5,$6,$7)""",
                    scope,
                    key,
                    message_id,
                    fingerprint,
                    ticket,
                    buffered,
                    now,
                )
            await db.execute(
                "INSERT INTO kamten_workshop_activity(scope,ticket,until_at) VALUES ($1,$2,$3)",
                scope,
                ticket,
                now + timedelta(minutes=5),
            )
            return Receipt(message_id, ticket, recovered=recovered)

    async def complete(
        self, scope: str, key: str, receipt: Receipt, payload: dict
    ) -> None:
        """仅由当前处理者保存回复，后续重试直接复用。"""
        await self.pool.execute(
            """UPDATE kamten_workshop_ingress SET response=$4,ticket=NULL
               WHERE scope=$1 AND request_key=$2 AND ticket=$3""",
            scope,
            key,
            receipt.ticket,
            json.dumps(payload, ensure_ascii=False),
        )

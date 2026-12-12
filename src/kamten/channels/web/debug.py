"""提供只读调试面板的数据读取、脱敏导出与反馈标注。"""

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from kamten.application.conversation import new_id, utc_now
from kamten.channels.web.history import WebHistory, WebThread
from kamten.channels.web.routes import require_browser_write
from kamten.identity.person import subject_for
from kamten.memory.journal import Journal
from kamten.observability.trace import TraceRecorder, redact
from kamten.tasks.store import TaskStore

# 未配置时默认保留七天轨迹，并限制最长保留期。
DEFAULT_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 90
# 导出文件格式版本，便于以后识别旧样本。
EXPORT_VERSION = 1
DIGEST = re.compile(r"[0-9a-f]{64}")


def configured_retention(env: Mapping[str, str] | None = None) -> int:
    """读取轨迹保留天数，非法值回退到默认值。"""
    source = os.environ if env is None else env
    try:
        value = int(source.get("KAMTEN_TRACE_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    return min(MAX_RETENTION_DAYS, max(1, value))


def configured_export(env: Mapping[str, str] | None = None) -> bool:
    """读取脱敏轨迹导出开关，默认允许本机导出。"""
    source = os.environ if env is None else env
    return source.get("KAMTEN_DEBUG_EXPORT", "1").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }


class FeedbackRequest(BaseModel):
    """用户在导出样本上提交的反馈标注。"""

    # 被标注的 Web 会话编号。
    thread_id: str
    # 导出样本的 SHA-256 摘要，用于确认标注对象。
    digest: str
    # 用户填写的简短说明。
    note: str


class DebugView:
    """聚合会话、轨迹、任务和记忆，供只读面板与导出使用。"""

    def __init__(
        self,
        history: WebHistory,
        store,
        tasks: TaskStore | None,
        journal: Journal | None,
        trace: TraceRecorder,
        *,
        pool: asyncpg.Pool | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        export_enabled: bool = True,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        """绑定现有服务；pool 为空时用进程内记录保存导出和反馈。"""
        self.history = history
        self.store = store
        self.tasks = tasks
        self.journal = journal
        self.trace = trace
        self.pool = pool
        self.retention_days = retention_days
        self.export_enabled = export_enabled
        self.now = now
        self._exports: set[tuple[str, str]] = set()
        self._feedback: list[dict] = []

    def router(self) -> APIRouter:
        """注册只读查询、脱敏导出和一条反馈标注写入。"""
        router = APIRouter(prefix="/debug")
        router.add_api_route("/summary", self.summary, methods=["GET"])
        router.add_api_route("/threads/{thread_id}", self.detail, methods=["GET"])
        router.add_api_route(
            "/threads/{thread_id}/export", self.export, methods=["GET"]
        )
        router.add_api_route(
            "/feedback",
            self.feedback,
            methods=["POST"],
            dependencies=[Depends(require_browser_write)],
            status_code=201,
        )
        return router

    async def _thread(self, thread_id: str) -> WebThread:
        """只允许读取本机 Web 入口创建的会话。"""
        thread = await self.history.get(thread_id)
        if thread is None:
            raise HTTPException(404, "找不到这条 Web 会话")
        return thread

    async def summary(self) -> dict:
        """返回面板首页需要的会话目录和保留信息。"""
        threads = await self.history.recent()
        return {
            "threads": [
                {"id": thread.id, "title": redact(thread.title, 60)}
                for thread in threads
            ],
            "retention_days": self.retention_days,
            "export_enabled": self.export_enabled,
            "trace_count": await self.trace.count(),
        }

    async def detail(self, thread_id: str) -> dict:
        """返回一条会话的脱敏消息、轨迹、任务、记忆和已有反馈。"""
        thread = await self._thread(thread_id)
        payload = await self._payload(thread)
        payload["feedback"] = await self._recent_feedback(thread.scope)
        return payload

    async def _payload(self, thread: WebThread) -> dict:
        """组装面板和导出共用的脱敏数据。"""
        messages = await self.store.load(thread.scope)
        tasks = await self.tasks.recent(thread.scope) if self.tasks else ()
        memory = (
            await self.journal.recent(subject_for(thread.scope)) if self.journal else ()
        )
        return {
            "thread": {"id": thread.id, "title": redact(thread.title, 60)},
            "messages": [
                {
                    "id": message.id,
                    "role": message.role.value,
                    "text": redact(message.text, 800),
                    "created_at": message.created_at.isoformat(),
                }
                for message in messages
            ],
            "turns": await self.trace.turns(thread.scope),
            "tasks": [
                {
                    **task.public(),
                    "prompt": redact(task.prompt, 400),
                    "result": redact(task.result, 800) if task.result else None,
                    "detail": redact(task.detail, 200) if task.detail else None,
                }
                for task in tasks
            ],
            "memory": [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "content": redact(item.content, 400),
                }
                for item in memory
            ],
        }

    async def export(self, thread_id: str) -> dict:
        """生成带摘要的脱敏样本，并登记摘要以便反馈追溯。"""
        if not self.export_enabled:
            raise HTTPException(403, "本机已关闭轨迹导出")
        thread = await self._thread(thread_id)
        payload = await self._payload(thread)
        payload["export"] = {
            "version": EXPORT_VERSION,
            "exported_at": self.now().isoformat(),
            "retention_days": self.retention_days,
        }
        canonical = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        await self._remember_export(digest, thread.scope)
        payload["digest"] = digest
        return payload

    async def _remember_export(self, digest: str, scope: str) -> None:
        """保存导出摘要，不保存样本正文。"""
        if self.pool is None:
            self._exports.add((digest, scope))
            return
        await self.pool.execute(
            """
            INSERT INTO kamten_debug_exports(digest,scope,created_at) VALUES ($1,$2,$3)
            ON CONFLICT (digest) DO NOTHING
            """,
            digest,
            scope,
            self.now(),
        )

    async def _known_export(self, digest: str, scope: str) -> bool:
        """确认反馈指向本会话曾经导出的样本。"""
        if self.pool is None:
            return (digest, scope) in self._exports
        return bool(
            await self.pool.fetchval(
                "SELECT EXISTS(SELECT 1 FROM kamten_debug_exports WHERE digest=$1 AND scope=$2)",
                digest,
                scope,
            )
        )

    async def _recent_feedback(self, scope: str) -> list[dict]:
        """返回当前会话最近二十条反馈标注。"""
        if self.pool is None:
            return [
                {
                    "id": item["id"],
                    "digest": item["digest"],
                    "note": redact(item["note"], 400),
                    "created_at": item["created_at"].isoformat(),
                }
                for item in reversed(self._feedback[-20:])
                if item["scope"] == scope
            ]
        rows = await self.pool.fetch(
            """
            SELECT id,digest,note,created_at FROM kamten_debug_feedback
            WHERE scope=$1 ORDER BY created_at DESC,id LIMIT 20
            """,
            scope,
        )
        return [
            {
                "id": row["id"],
                "digest": row["digest"],
                "note": redact(row["note"], 400),
                "created_at": row["created_at"].isoformat(),
            }
            for row in rows
        ]

    async def feedback(self, body: FeedbackRequest) -> dict:
        """记录用户对脱敏样本的反馈，并保持与导出摘要关联。"""
        digest = body.digest.strip().lower()
        note = body.note.strip()
        if not DIGEST.fullmatch(digest):
            raise ValueError("导出摘要格式无效")
        if not 1 <= len(note) <= 1000:
            raise ValueError("反馈须为 1 至 1000 字")
        thread = await self._thread(body.thread_id)
        if not await self._known_export(digest, thread.scope):
            raise HTTPException(409, "请先导出当前会话的脱敏轨迹")
        record = {
            "id": new_id(),
            "digest": digest,
            "scope": thread.scope,
            "note": note,
            "created_at": self.now(),
        }
        if self.pool is None:
            self._feedback.append(record)
        else:
            await self.pool.execute(
                """
                INSERT INTO kamten_debug_feedback(id,digest,scope,note,created_at)
                VALUES ($1,$2,$3,$4,$5)
                """,
                record["id"],
                digest,
                thread.scope,
                note,
                record["created_at"],
            )
        return {"saved": True, "id": record["id"]}

    async def purge(self) -> int:
        """删除超过保留期的轨迹、导出摘要和反馈。"""
        before = self.now() - timedelta(days=self.retention_days)
        removed = await self.trace.purge(before)
        if self.pool is None:
            self._exports = set()
            self._feedback = [
                item for item in self._feedback if item["created_at"] >= before
            ]
            return removed
        await self.pool.execute(
            "DELETE FROM kamten_debug_exports WHERE created_at < $1", before
        )
        await self.pool.execute(
            "DELETE FROM kamten_debug_feedback WHERE created_at < $1", before
        )
        return removed


__all__ = [
    "DebugView",
    "FeedbackRequest",
    "configured_export",
    "configured_retention",
]

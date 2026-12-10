"""维护 Web 会话目录及显示名称。"""

from dataclasses import dataclass

import asyncpg

from kamten.application.conversation import new_id

UNTITLED = "新对话"


@dataclass(frozen=True, slots=True)
class WebThread:
    """左栏显示的一条浏览器会话。"""

    # 浏览器使用的公开编号，仅能映射到 Web 会话。
    id: str
    # 用户第一条有效输入的摘要。
    title: str

    @property
    def scope(self) -> str:
        """返回与 CLI 和 QQ 相互隔离的会话范围。"""
        return "web:" + self.id

    def payload(self) -> dict[str, str]:
        """返回浏览器需要的编号和标题。"""
        return {"id": self.id, "title": self.title}


class WebHistory:
    """通过当前进程或 PostgreSQL 保存 Web 会话目录。"""

    def __init__(self, pool: asyncpg.Pool | None) -> None:
        """接受可选的 PostgreSQL 连接池。"""
        self._pool = pool
        self._threads: dict[str, WebThread] = {}

    async def create(self) -> WebThread:
        """创建一个拥有独立范围的新会话。"""
        thread = WebThread(new_id(), UNTITLED)
        if self._pool is None:
            self._threads[thread.id] = thread
        else:
            await self._pool.execute(
                "INSERT INTO kamten_web_threads(id,title) VALUES ($1,$2)",
                thread.id,
                thread.title,
            )
        return thread

    async def get(self, key: str) -> WebThread | None:
        """仅查找通过 Web 入口创建的会话。"""
        if self._pool is None:
            return self._threads.get(key)
        row = await self._pool.fetchrow(
            "SELECT id,title FROM kamten_web_threads WHERE id=$1", key
        )
        return WebThread(row["id"], row["title"]) if row is not None else None

    async def recent(self) -> tuple[WebThread, ...]:
        """按活动时间返回最近的 100 条会话。"""
        if self._pool is None:
            return tuple(reversed(tuple(self._threads.values())[-100:]))
        rows = await self._pool.fetch(
            "SELECT id,title FROM kamten_web_threads ORDER BY updated_at DESC,id LIMIT 100"
        )
        return tuple(WebThread(row["id"], row["title"]) for row in rows)

    async def touch(self, thread: WebThread, text: str) -> WebThread:
        """更新会话排序，首条消息可补充标题。"""
        title = " ".join(text.split())[:28] or "图片对话"
        if self._pool is None:
            current = self._threads.pop(thread.id)
            updated = WebThread(
                thread.id, title if current.title == UNTITLED else current.title
            )
            self._threads[thread.id] = updated
            return updated
        saved = await self._pool.fetchval(
            """
            UPDATE kamten_web_threads SET updated_at=now(),
              title=CASE WHEN title=$2 THEN $3 ELSE title END WHERE id=$1 RETURNING title
            """,
            thread.id,
            UNTITLED,
            title,
        )
        return WebThread(thread.id, saved)

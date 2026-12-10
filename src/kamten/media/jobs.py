"""记录图像作业的状态及只接受一次成功结果的规则。"""

import asyncio
import hashlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import time

from kamten.media.archive import Archive
from kamten.media.creation import ImageProvider
from kamten.media.images import Picture, decode_picture


@dataclass(frozen=True, slots=True)
class ImageJob:
    """供命令行和会话端查询的一条作业记录。"""

    # 由调用方提供的请求编号。
    id: str
    # 当前执行状态。成功、失败、取消和超时是终止状态。
    state: str
    # 已校验并归档的 JPEG 结果，未成功时为空。
    output: Path | None = None


class ImageJobs:
    """限制同一会话中同一编号只启动一次的图像作业。"""

    def __init__(
        self, archive: Archive, provider: ImageProvider, *, timeout: float = 45
    ) -> None:
        """绑定归档、执行服务和超时时间（秒）。"""
        self._archive = archive
        self._provider = provider
        self._timeout = timeout
        with closing(archive.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS image_jobs (
                scope TEXT, id TEXT, fingerprint TEXT, state TEXT, deadline REAL, artifact TEXT,
                PRIMARY KEY(scope,id))""")

    def status(self, scope: str, key: str) -> ImageJob | None:
        """读取作业状态；超过期限的未完成作业标记为超时。"""
        with closing(self._archive.connect()) as db, db:
            db.execute(
                "UPDATE image_jobs SET state='timeout' WHERE scope=? AND id=? AND state='running' AND deadline<=?",
                (scope, key, time()),
            )
            row = db.execute(
                "SELECT state,artifact FROM image_jobs WHERE scope=? AND id=?",
                (scope, key),
            ).fetchone()
        return (
            ImageJob(key, row[0], self._archive.root / row[1] if row[1] else None)
            if row
            else None
        )

    def _start(self, scope: str, key: str, fingerprint: str) -> bool:
        """原子占用新作业编号，重复提交时核对内容一致。"""
        with closing(self._archive.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT fingerprint FROM image_jobs WHERE scope=? AND id=?",
                (scope, key),
            ).fetchone()
            if row:
                if row[0] != fingerprint:
                    raise ValueError("同一作业编号不能提交不同内容")
                return False
            db.execute(
                "INSERT INTO image_jobs VALUES (?,?,?,'running',?,NULL)",
                (scope, key, fingerprint, time() + self._timeout),
            )
            return True

    def _finish(
        self, scope: str, key: str, state: str, artifact: str | None = None
    ) -> bool:
        """仅允许执行中的作业被首次有效结果或终止操作更新。"""
        with closing(self._archive.connect()) as db, db:
            db.execute(
                "UPDATE image_jobs SET state='timeout' WHERE scope=? AND id=? AND state='running' AND deadline<=?",
                (scope, key, time()),
            )
            result = db.execute(
                "UPDATE image_jobs SET state=?,artifact=? WHERE scope=? AND id=? AND state='running'",
                (state, artifact, scope, key),
            )
            return bool(result.rowcount)

    def cancel(self, scope: str, key: str) -> bool:
        """取消可见的执行中作业。迟到结果将被丢弃。"""
        return self._finish(scope, key, "cancelled")

    async def run(
        self, scope: str, key: str, prompt: str, reference: Picture | None = None
    ) -> ImageJob:
        """生成或编辑并归档图片。重复请求读取既有作业状态。"""
        prompt = prompt.strip()
        if not 1 <= len(prompt) <= 2000 or not 1 <= len(key) <= 100:
            raise ValueError("作业编号或提示词长度超出范围")
        fingerprint = hashlib.sha256(
            (prompt + "\0" + (reference.digest if reference else "")).encode()
        ).hexdigest()
        if not self._start(scope, key, fingerprint):
            return self.status(scope, key)
        namespace = "job:" + hashlib.sha256((scope + "\0" + key).encode()).hexdigest()
        try:
            async with asyncio.timeout(self._timeout):
                source = await self._provider.create(prompt, reference)
                picture = await asyncio.to_thread(decode_picture, source)
        except asyncio.CancelledError:
            self.cancel(scope, key)
            raise
        except TimeoutError:
            self._finish(scope, key, "timeout")
        except (ValueError, OSError):
            self._finish(scope, key, "failed")
        else:
            item = self._archive.put(namespace, "generated", prompt, picture.preview)
            if not self._finish(scope, key, "done", item.id):
                # 用户取消或超时之后，提供者仍返回的文件不得成为作业结果。
                self._archive.remove(namespace, "generated", item.id)
        return self.status(scope, key)

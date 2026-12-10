"""导入表情素材，按文字含义、反馈和冷却规则选取。"""

import asyncio
from contextlib import closing
from math import sqrt
from pathlib import Path
from time import time

from kamten.media.archive import Archive, Artifact
from kamten.media.images import decode_picture, read_file
from kamten.memory.embedding import Embedder


def similarity(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """返回向量的余弦相似度，空内容视为不相似。"""
    if len(a) != len(b):
        return 0
    scale = sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / scale if scale else 0


class StickerShelf:
    """按会话管理素材标签、最近使用和显式反馈。"""

    def __init__(
        self, archive: Archive, embedder: Embedder, *, cooldown: int = 60
    ) -> None:
        """绑定归档和向量生成器，冷却时间单位为秒。"""
        self.archive = archive
        self.embedder = embedder
        self.cooldown = cooldown
        with closing(archive.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS sticker_use (
                scope TEXT, id TEXT, used REAL NOT NULL, score INTEGER NOT NULL DEFAULT 0,
                voted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,id))""")

    def import_file(self, scope: str, path: Path, label: str) -> Artifact:
        """校验并导入带标签的图片，只保留压缩预览。"""
        if not label.strip() or len(label) > 200:
            raise ValueError("表情说明需要 1 至 200 个字符")
        picture = decode_picture(read_file(path))
        return self.archive.put(scope, "sticker", label.strip(), picture.preview)

    def _claim(self, scope: str, key: str, now: float) -> bool:
        """只允许仍存在且冷却结束的素材被本次选取。"""
        with closing(self.archive.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            present = db.execute(
                "SELECT 1 FROM artifacts WHERE scope=? AND kind='sticker' AND id=?",
                (scope, key),
            ).fetchone()
            prior = db.execute(
                "SELECT used FROM sticker_use WHERE scope=? AND id=?", (scope, key)
            ).fetchone()
            if not present or (prior and prior[0] > now - self.cooldown):
                return False
            db.execute(
                """INSERT INTO sticker_use(scope,id,used) VALUES (?,?,?)
                ON CONFLICT(scope,id) DO UPDATE SET used=excluded.used,voted=0""",
                (scope, key, now),
            )
            return True

    async def pick(self, scope: str, text: str) -> Artifact | None:
        """从同一会话挑选语义相关且可以再次使用的素材。"""
        if not text.strip():
            return None
        candidates = await asyncio.to_thread(
            self.archive.find, scope, "sticker", limit=48
        )
        if not candidates:
            return None
        vectors = await self.embedder.embed(
            (text[:300], *(item.label for item in candidates))
        )
        with closing(self.archive.connect()) as db:
            feedback = dict(
                db.execute(
                    "SELECT id,score FROM sticker_use WHERE scope=?", (scope,)
                ).fetchall()
            )
        ranked = sorted(
            (
                (
                    similarity(vectors[0], v) + feedback.get(item.id, 0) * 0.025,
                    item.id,
                    item,
                )
                for item, v in zip(candidates, vectors[1:], strict=True)
                if similarity(vectors[0], v) > 0.10
            ),
            key=lambda row: (-row[0], row[1]),
        )
        for _, key, item in ranked:
            if await asyncio.to_thread(self._claim, scope, key, time()):
                return item
        return None

    def vote(self, scope: str, key: str, score: int) -> bool:
        """对当前会话已选取的素材评分，每次选取最多接受一次。"""
        if score not in (-1, 1):
            raise ValueError("反馈只接受 1 或 -1")
        with closing(self.archive.connect()) as db, db:
            return bool(
                db.execute(
                    """UPDATE sticker_use SET score=max(-5,min(5,score+?)),voted=1
                WHERE scope=? AND id=? AND voted=0
                AND EXISTS (SELECT 1 FROM artifacts WHERE scope=? AND kind='sticker' AND id=?)""",
                    (score, scope, key, scope, key),
                ).rowcount
            )

    def remove(self, scope: str, key: str) -> bool:
        """删除素材及其会话反馈，并清除无引用的文件。"""
        removed = self.archive.remove(scope, "sticker", key)
        if removed:
            with closing(self.archive.connect()) as db, db:
                db.execute(
                    "DELETE FROM sticker_use WHERE scope=? AND id=?", (scope, key)
                )
        return removed

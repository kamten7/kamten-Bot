"""按会话保存媒体文件及其搜索记录。"""

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True, slots=True)
class Artifact:
    """一条归档记录及其本地文件。"""

    # 内容哈希编号。
    id: str
    # 可显示和搜索的文字。
    label: str
    # 对应的本地文件。
    path: Path


class Archive:
    """使用 SQLite 管理引用，同样的文件内容只保存一份。"""

    def __init__(self, root: Path) -> None:
        """打开媒体目录并初始化本地记录表。"""
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS artifacts (
                scope TEXT, kind TEXT, id TEXT, label TEXT,
                PRIMARY KEY (scope,kind,id)
            )""")

    def connect(self) -> sqlite3.Connection:
        """打开一个短生命周期的数据库连接。"""
        return sqlite3.connect(self.root / "catalog.sqlite3", timeout=4)

    def put(self, scope: str, kind: str, label: str, contents: bytes) -> Artifact:
        """原子写入文件并登记当前会话的引用。"""
        key = hashlib.sha256(contents).hexdigest()
        destination = self.root / key
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not destination.is_file():
                with NamedTemporaryFile(dir=self.root, delete=False) as handle:
                    handle.write(contents)
                staged = Path(handle.name)
                try:
                    staged.replace(destination)
                finally:
                    staged.unlink(missing_ok=True)
            db.execute(
                "INSERT INTO artifacts VALUES (?,?,?,?) ON CONFLICT DO UPDATE SET label=excluded.label",
                (scope, kind, key, label[:4000]),
            )
        return Artifact(key, label[:4000], destination)

    def find(
        self, scope: str, kind: str, query: str = "", *, limit: int = 12
    ) -> tuple[Artifact, ...]:
        """返回当前会话中标签包含关键词的产物。"""
        with closing(self.connect()) as db:
            rows = db.execute(
                """SELECT id,label FROM artifacts WHERE scope=? AND kind=?
                AND instr(lower(label),lower(?))>0 ORDER BY rowid DESC LIMIT ?""",
                (scope, kind, query, limit),
            ).fetchall()
        return tuple(Artifact(key, label, self.root / key) for key, label in rows)

    def get(self, scope: str, kind: str, key: str) -> Artifact | None:
        """按会话、类别和编号核对单个归档引用。"""
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT label FROM artifacts WHERE scope=? AND kind=? AND id=?",
                (scope, kind, key),
            ).fetchone()
        return Artifact(key, row[0], self.root / key) if row is not None else None

    def remove(self, scope: str, kind: str, key: str) -> bool:
        """删除本会话的引用，仅在没有其他引用时删除文件。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute(
                "DELETE FROM artifacts WHERE scope=? AND kind=? AND id=?",
                (scope, kind, key),
            ).rowcount
            if (
                found
                and not db.execute(
                    "SELECT 1 FROM artifacts WHERE id=?", (key,)
                ).fetchone()
            ):
                (self.root / key).unlink(missing_ok=True)
        return bool(found)

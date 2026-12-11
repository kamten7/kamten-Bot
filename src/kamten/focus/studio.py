"""在本地素材目录保存会话范围内的创作项目。"""

from contextlib import closing
from pathlib import Path
from sqlite3 import Row

from kamten.application.conversation import new_id
from kamten.media.archive import Archive
from kamten.media.images import Picture
from kamten.media.jobs import ImageJobs


class Studio:
    """复用素材归档和第五步的图像作业。"""

    def __init__(self, archive: Archive, jobs: ImageJobs) -> None:
        """准备创作项目表，素材和项目使用同一份本地数据库。"""
        self.archive = archive
        self.jobs = jobs
        with closing(archive.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS focus_projects (
                scope TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL,
                prompt TEXT NOT NULL, job_id TEXT,
                PRIMARY KEY (scope, id)
            )""")

    def list_projects(self, scope: str) -> list[dict]:
        """列出当前会话最近创建的二十个项目。"""
        with closing(self.archive.connect()) as db:
            db.row_factory = Row
            rows = db.execute(
                "SELECT id, title, prompt, job_id FROM focus_projects WHERE scope=? ORDER BY rowid DESC LIMIT 20",
                (scope,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, scope: str, project: str) -> dict | None:
        """用会话和编号共同定位项目。"""
        with closing(self.archive.connect()) as db:
            db.row_factory = Row
            row = db.execute(
                "SELECT id, title, prompt, job_id FROM focus_projects WHERE scope=? AND id=?",
                (scope, project),
            ).fetchone()
        return dict(row) if row is not None else None

    def create(self, scope: str, title: str, prompt: str) -> dict:
        """创建项目并记录经过长度检查的标题和初始提示词。"""
        if not title.strip():
            raise ValueError("项目标题不能为空")
        project = new_id()
        with closing(self.archive.connect()) as db, db:
            db.execute(
                "INSERT INTO focus_projects(scope,id,title,prompt) VALUES (?,?,?,?)",
                (scope, project, title.strip(), prompt.strip()),
            )
        return {
            "id": project,
            "title": title.strip(),
            "prompt": prompt.strip(),
            "job_id": None,
        }

    def assets(self, scope: str, project: str) -> list[dict]:
        """列出该项目的角色素材及内容编号。"""
        return [
            {"id": item.id, "label": item.label}
            for item in self.archive.find(
                f"project:{scope}:{project}", "role", limit=20
            )
        ]

    def add_asset(self, scope: str, project: str, label: str, picture: Picture) -> dict:
        """保存经过验证的角色预览，去除原图元数据。"""
        if not label.strip():
            raise ValueError("角色名称不能为空")
        item = self.archive.put(
            f"project:{scope}:{project}", "role", label.strip(), picture.preview
        )
        return {"id": item.id, "label": item.label}

    def reference(self, scope: str, project: str, asset: str) -> Path | None:
        """只读取在当前项目登记的角色素材。"""
        item = self.archive.get(f"project:{scope}:{project}", "role", asset)
        return item.path if item is not None else None

    def update_result(self, scope: str, project: str, prompt: str, job_id: str) -> None:
        """记录最近一次完成的生成作业和对应提示词。"""
        with closing(self.archive.connect()) as db, db:
            db.execute(
                "UPDATE focus_projects SET prompt=?, job_id=? WHERE scope=? AND id=?",
                (prompt, job_id, scope, project),
            )

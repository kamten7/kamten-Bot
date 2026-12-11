"""验证创作聚焦能够持久化项目并复用图像生成。"""

import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from PIL import Image

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import MemoryStore
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
from kamten.focus.studio import Studio
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions

WRITE = {"X-Kamten-Request": "1"}


class StudioTests(unittest.IsolatedAsyncioTestCase):
    """从 Web 接口验证一次离线创作。"""

    async def test_project_and_asset_survive_mode_exit(self):
        """退出后收回授权，项目、素材和图像结果仍可查询。"""
        with tempfile.TemporaryDirectory() as work:
            archive = Archive(Path(work))
            jobs = ImageJobs(archive, OfflineImageProvider())
            studio = Studio(archive, jobs)
            store = MemoryStore()
            panel = WebPanel(
                WebHistory(None),
                store,
                build_conversation(None, max_rounds=3, timeout=10, store=store),
                Persona(PersonaOptions(), MemoryEnergyStore()),
                Vision(),
                offline=True,
                journal=None,
                search=None,
                jobs=jobs,
                studio=studio,
            )
            async with AsyncClient(
                transport=ASGITransport(app=create_app(panel)),
                base_url="http://127.0.0.1",
            ) as client:
                thread = (await client.post("/api/threads", headers=WRITE)).json()
                focus = f"/api/threads/{thread['id']}/focus"
                token = (
                    await client.post(focus, json={"mode": "creative"}, headers=WRITE)
                ).json()["token"]
                headers = {**WRITE, "X-Kamten-Focus": token}
                projects = focus + "/projects"
                created = await client.post(
                    projects,
                    json={"title": "人物设定", "prompt": "夜景"},
                    headers=headers,
                )
                self.assertEqual(created.status_code, 201, created.text)
                project = created.json()
                path = projects + "/" + project["id"]
                image = BytesIO()
                Image.new("RGB", (16, 16), "blue").save(image, format="PNG")
                imported = await client.post(
                    path + "/assets",
                    data={"label": "角色"},
                    files={"image": ("role.png", image.getvalue())},
                    headers=headers,
                )
                self.assertEqual(imported.status_code, 201, imported.text)
                result = await client.post(
                    path + "/render",
                    json={"prompt": "蓝色夜景", "asset": imported.json()["id"]},
                    headers=headers,
                )
                self.assertEqual(result.status_code, 201, result.text)
                self.assertEqual(
                    (await client.get(result.json()["url"])).status_code, 200
                )
                exited = await client.post(
                    focus + "/exit", json={"token": token}, headers=WRITE
                )
                self.assertIn("已生成图像", exited.json()["previous"]["summary"])
                self.assertEqual(
                    (await client.get(path, headers=headers)).status_code, 409
                )
            restored = Studio(archive, jobs)
            self.assertEqual(
                restored.get("web:" + thread["id"], project["id"])["prompt"], "蓝色夜景"
            )
            self.assertIsNone(restored.get("web:other", project["id"]))

"""验证本机网页的会话隔离、上传和创作接口。"""

import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import MemoryStore
from kamten.channels.web.history import WebHistory
from kamten.channels.web.server import WebPanel
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions

HEADERS = {"X-Kamten-Request": "1"}


class WebTests(unittest.IsolatedAsyncioTestCase):
    """通过本地 HTTP 请求验证工作台调用契约。"""

    async def test_session_image_creation_and_boundary(self):
        """验证独立会话、图像上传、创作图片及跨来源拒绝。"""
        with tempfile.TemporaryDirectory() as directory:
            store = MemoryStore()
            persona = Persona(PersonaOptions(), MemoryEnergyStore())
            conversation = build_conversation(
                None, max_rounds=4, timeout=10, store=store, persona=persona
            )
            jobs = ImageJobs(Archive(Path(directory)), OfflineImageProvider())
            panel = WebPanel(
                WebHistory(None),
                store,
                conversation,
                persona,
                Vision(),
                offline=True,
                journal=None,
                search=None,
                jobs=jobs,
            )
            async with TestClient(TestServer(panel.application())) as client:
                document = await client.get("/")
                self.assertEqual(document.status, 200)
                self.assertIn("kamten-Bot", await document.text())
                script = await client.get("/assets/app.js")
                self.assertEqual(script.status, 200)
                self.assertIn("sendMessage", await script.text())
                self.assertEqual((await client.get("/assets/unknown")).status, 404)
                rejected = await client.post(
                    "/api/threads", headers={**HEADERS, "Origin": "https://other.test"}
                )
                self.assertEqual(rejected.status, 403)
                created = await (
                    await client.post("/api/threads", headers=HEADERS)
                ).json()
                second = await (
                    await client.post("/api/threads", headers=HEADERS)
                ).json()
                root = f"/api/threads/{created['id']}"
                other = f"/api/threads/{second['id']}"
                image = BytesIO()
                Image.new("RGB", (9, 8), "red").save(image, format="PNG")
                data = FormData()
                data.add_field("text", "看看")
                data.add_field(
                    "images",
                    image.getvalue(),
                    filename="fixture.png",
                    content_type="image/png",
                )
                response = await client.post(
                    root + "/messages", data=data, headers=HEADERS
                )
                answer = await response.json()
                self.assertEqual(response.status, 200, answer)
                self.assertIn("9×8", answer["reply"]["text"])
                self.assertEqual(
                    (await (await client.get(other)).json())["messages"], []
                )
                generated = await (
                    await client.post(
                        root + "/images", data={"text": "黄昏"}, headers=HEADERS
                    )
                ).json()
                self.assertEqual(
                    (await client.get(generated["url"])).content_type, "image/jpeg"
                )
                self.assertEqual(
                    (await client.get(generated["url"].replace(root, other))).status,
                    404,
                )
                self.assertEqual((await client.get(other + "/memory")).status, 409)

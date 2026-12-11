"""验证本机网页的会话隔离、上传和创作接口。"""

import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from PIL import Image

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import MemoryStore
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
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
            async with AsyncClient(
                transport=ASGITransport(app=create_app(panel, serve_assets=True)),
                base_url="http://127.0.0.1",
            ) as client:
                document = await client.get("/")
                self.assertEqual(document.status_code, 200)
                self.assertIn("kamten-Bot", document.text)
                script = await client.get("/assets/app.js")
                self.assertEqual(script.status_code, 200)
                self.assertIn("sendMessage", script.text)
                self.assertEqual((await client.get("/assets/unknown")).status_code, 404)
                rejected = await client.post(
                    "/api/threads", headers={**HEADERS, "Origin": "https://other.test"}
                )
                self.assertEqual(rejected.status_code, 403)
                created = (await client.post("/api/threads", headers=HEADERS)).json()
                second = (await client.post("/api/threads", headers=HEADERS)).json()
                root = f"/api/threads/{created['id']}"
                other = f"/api/threads/{second['id']}"
                image = BytesIO()
                Image.new("RGB", (9, 8), "red").save(image, format="PNG")
                response = await client.post(
                    root + "/messages",
                    data={"text": "看看"},
                    files={"images": ("fixture.png", image.getvalue(), "image/png")},
                    headers=HEADERS,
                )
                answer = response.json()
                self.assertEqual(response.status_code, 200, answer)
                self.assertIn("9×8", answer["reply"]["text"])
                self.assertEqual((await client.get(other)).json()["messages"], [])
                generated = (
                    await client.post(
                        root + "/images", data={"text": "黄昏"}, headers=HEADERS
                    )
                ).json()
                self.assertEqual(
                    (await client.get(generated["url"])).headers["content-type"],
                    "image/jpeg",
                )
                self.assertEqual(
                    (
                        await client.get(generated["url"].replace(root, other))
                    ).status_code,
                    404,
                )
                self.assertEqual((await client.get(other + "/memory")).status_code, 409)

            with patch("kamten.channels.web.server.MAX_FORM", 1024):
                api = create_app(panel)
            async with AsyncClient(
                transport=ASGITransport(app=api), base_url="http://127.0.0.1"
            ) as client:
                self.assertEqual((await client.get("/")).status_code, 404)
                docs = await client.get("/docs")
                self.assertEqual(docs.status_code, 200)
                self.assertIn("Swagger UI", docs.text)
                schema = (await client.get("/openapi.json")).json()
                post = schema["paths"]["/api/threads/{thread_id}/messages"]["post"]
                self.assertIn("multipart/form-data", post["requestBody"]["content"])
                self.assertIn(
                    "X-Kamten-Request", [param["name"] for param in post["parameters"]]
                )
                self.assertEqual((await client.post("/api/threads")).status_code, 403)

                async def oversized():
                    """以分块方式发送超限内容，覆盖缺少 Content-Length 的情形。"""
                    yield b"text=" + b"x" * 700
                    yield b"x" * 700

                response = await client.post(
                    root + "/messages",
                    content=oversized(),
                    headers={
                        **HEADERS,
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
                self.assertEqual(response.status_code, 413, response.text)
                self.assertEqual(response.json(), {"error": "上传内容超过大小限制"})

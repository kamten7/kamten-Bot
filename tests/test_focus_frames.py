"""验证相机帧许可与独立 Android 离线控件。"""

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
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions

WRITE = {"X-Kamten-Request": "1"}


class FrameTests(unittest.IsolatedAsyncioTestCase):
    """通过离线 HTTP 调用核对授权和资源回收。"""

    async def test_capture_revoke_and_switch(self):
        """同意两帧摘要处理，撤销旧许可后切换 Android 离线树。"""
        with tempfile.TemporaryDirectory() as work:
            store = MemoryStore()
            panel = WebPanel(
                WebHistory(None),
                store,
                build_conversation(None, max_rounds=3, timeout=10),
                Persona(PersonaOptions(), MemoryEnergyStore()),
                Vision(),
                offline=True,
                journal=None,
                search=None,
                jobs=ImageJobs(Archive(Path(work)), OfflineImageProvider()),
            )
            async with AsyncClient(
                transport=ASGITransport(app=create_app(panel)),
                base_url="http://127.0.0.1",
            ) as client:
                thread = (await client.post("/api/threads", headers=WRITE)).json()
                path = f"/api/threads/{thread['id']}/focus"
                entered = (
                    await client.post(path, json={"mode": "camera"}, headers=WRITE)
                ).json()
                headers = {**WRITE, "X-Kamten-Focus": entered["token"]}
                grant = await client.post(
                    path + "/frames/consent", json={"enabled": True}, headers=headers
                )
                self.assertEqual(grant.status_code, 200)
                capture = {**headers, "X-Kamten-Capture": grant.json()["capture"]}
                frames = []
                for color in ("red", "blue"):
                    buffer = BytesIO()
                    Image.new("RGB", (12, 16), color).save(buffer, format="PNG")
                    frames.append(("images", (color + ".png", buffer.getvalue())))
                result = await client.post(
                    path + "/frames", files=frames, headers=capture
                )
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["distinct"], 2)
                revoked = await client.post(
                    path + "/frames/consent", json={"enabled": False}, headers=headers
                )
                self.assertIsNone(revoked.json()["capture"])
                self.assertEqual(
                    (
                        await client.post(
                            path + "/frames", files=frames, headers=capture
                        )
                    ).status_code,
                    409,
                )
                self.assertEqual(
                    list(Path(work).iterdir()), [Path(work) / "catalog.sqlite3"]
                )
                android = (
                    await client.post(path, json={"mode": "android"}, headers=WRITE)
                ).json()
                self.assertIn("用户撤销多帧输入", android["previous"]["summary"])
                headers["X-Kamten-Focus"] = android["token"]
                demo = await client.get(path + "/demo", headers=headers)
                self.assertEqual(demo.status_code, 200, demo.text)
                self.assertFalse(demo.json()["native"])

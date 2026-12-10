"""从真实命令入口与模拟网关验证媒体链路。"""

import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread

from PIL import Image

from kamten.channels.qq.chat import QQChat, QQOutbound, QQPolicy
from kamten.channels.qq.media import QQMedia
from kamten.channels.qq.onebot import Event, Segment, Target
from kamten.media.archive import Archive
from kamten.media.creation import RemoteImageProvider
from kamten.media.images import decode_picture
from kamten.media.vision import Vision


def image_bytes() -> bytes:
    """生成一张可用于 HTTP 模拟和路径验证的测试图片。"""
    output = BytesIO()
    Image.new("RGB", (45, 32), "teal").save(output, format="PNG")
    return output.getvalue()


class Gateway:
    """模拟 OneBot 图片导出以及消息确认。"""

    def __init__(self, path: Path) -> None:
        """记录导出路径和所有网关操作。"""
        self.path = path
        self.calls = []

    async def call(self, action, params):
        """返回当前图片的路径，并记录出站操作。"""
        self.calls.append((action, params))
        return {"file": str(self.path)} if action == "get_image" else {}


class CaptureConversation:
    """记录会话得到的图片与文本，再返回固定确认。"""

    def __init__(self) -> None:
        """初始化最近一次输入。"""
        self.message = None

    async def reply(self, incoming):
        """保存传入会话的内容，并生成供发送器使用的回复。"""
        from types import SimpleNamespace

        self.message = incoming
        return SimpleNamespace(message=SimpleNamespace(text="图片已读。"))


class FlowTests(unittest.IsolatedAsyncioTestCase):
    """验证真实 I/O 与模拟外部服务之间的连接。"""

    async def test_qq_picture_followed_by_text_and_draw_reply(self):
        """验证同批先图后文仍携带图片，管理员画图可返回图片消息。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "image.png"
            path.write_bytes(image_bytes())
            gateway = Gateway(path)
            archive = Archive(root / "media")
            media = QQMedia(gateway, root, Vision(), archive)
            conv = CaptureConversation()
            chat = QQChat(
                QQPolicy(1, frozenset({2}), frozenset({3}), frozenset({2})),
                conv,
                QQOutbound(gateway),
                switch_model=lambda: False,
                media=media,
            )
            target = Target(2, 3)
            mention = Segment("at", {"qq": "1"})
            first = Event(
                1, target, 1, (mention, Segment("image", {"file": "mock"})), 0
            )
            second = Event(
                1, target, 2, (mention, Segment("text", {"text": "看看"})), 0
            )
            chat.observe(first)
            try:
                await chat.handle((first, second))
                self.assertEqual(len(conv.message.images), 1)
                self.assertIn("看看", conv.message.text)
                self.assertEqual(
                    sum(name == "get_image" for name, _ in gateway.calls), 1
                )
                draw = Event(
                    1, Target(2), 3, (Segment("text", {"text": "/draw 本地验证"}),), 0
                )
                await chat.handle((draw,))
                outgoing = gateway.calls[-1][1]["message"][0]
                self.assertEqual(outgoing["type"], "image")
                self.assertTrue(outgoing["data"]["file"].startswith("base64://"))
            finally:
                await chat.close()
                await media.close()

    async def test_compatible_creation_generation_and_edit(self):
        """通过本机 HTTP 服务核对两个创作接口和真实返回图片。"""
        requests = []

        class Handler(BaseHTTPRequestHandler):
            """记录兼容接口请求，并返回内联图片。"""

            def do_POST(self):
                """记录路径与请求体，发送一个固定图片。"""
                incoming = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, incoming))
                body = json.dumps(
                    {"data": [{"b64_json": base64.b64encode(image_bytes()).decode()}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                """关闭验证用服务日志。"""

        with HTTPServer(("127.0.0.1", 0), Handler) as service:
            thread = Thread(target=service.serve_forever, daemon=True)
            thread.start()
            try:
                provider = RemoteImageProvider(
                    f"http://127.0.0.1:{service.server_port}/v1", "fixture", ""
                )
                generated = decode_picture(await provider.create("text", None))
                edited = decode_picture(await provider.create("edit", generated))
                self.assertEqual(edited.size, (45, 32))
            finally:
                await asyncio.to_thread(service.shutdown)
                thread.join(timeout=2)
        self.assertEqual(
            [path for path, _ in requests],
            ["/v1/images/generations", "/v1/images/edits"],
        )
        self.assertIn(b"reference.jpg", requests[1][1])

    async def test_offline_cli_picture_generate_and_edit(self):
        """用子进程验证离线图片读取、文件输出及参考图编辑。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "input.png", root / "output.jpg"
            source.write_bytes(image_bytes())

            async def run(*args):
                """在没有项目服务凭据的独立进程执行 CLI。"""
                env = {
                    k: v for k, v in os.environ.items() if not k.startswith("KAMTEN_")
                }
                env["PYTHONIOENCODING"] = "utf-8"
                call = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-m", "kamten", *args],
                    env=env,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=20,
                )
                self.assertEqual(call.returncode, 0, call.stderr)
                return call.stdout

            self.assertIn("45×32", await run("chat", "看看", "--image", str(source)))
            prefix = ("media", "--root", str(root / "catalog"))
            self.assertIn(
                "done",
                await run(
                    *prefix, "generate", "示例", "--id", "one", "--output", str(output)
                ),
            )
            self.assertIn(
                "done",
                await run(
                    *prefix,
                    "generate",
                    "编辑",
                    "--id",
                    "two",
                    "--reference",
                    str(output),
                ),
            )
            with Image.open(output) as image:
                self.assertEqual(image.format, "JPEG")

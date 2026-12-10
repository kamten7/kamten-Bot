"""验证图片内容校验、缓存和原生图像消息。"""

import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image

from kamten.media.images import PictureCache, decode_picture
from kamten.media.vision import Vision
from kamten.models.client import CompatibleModel, ModelError, ModelMessage


def sample() -> bytes:
    """生成用于断言尺寸和格式的内存图片。"""
    output = BytesIO()
    Image.new("RGB", (12, 9), "red").save(output, format="PNG")
    return output.getvalue()


class VisionTests(unittest.IsolatedAsyncioTestCase):
    """覆盖图片处理入口与模型协议。"""

    async def test_content_validation_cached_preview_and_budget(self):
        """验证错误格式、同内容复用以及单轮张数限制。"""
        with self.assertRaises(ValueError):
            decode_picture(b"fake")
        with tempfile.TemporaryDirectory() as local:
            first, second = (Path(local) / name for name in ("first.png", "second.png"))
            first.write_bytes(sample())
            second.write_bytes(sample())
            cache = PictureCache()
            image = await cache.load(first)
            self.assertIs(image, await cache.load(second))
        with self.assertRaises(ValueError):
            await Vision().prepare("检查", (image,) * 4)

    async def test_native_image_and_description_fallback(self):
        """验证原生模型收到图片，描述失败时回退到元数据。"""
        pictures = (decode_picture(sample()),)
        payloads = []

        def transport(url, key, body, timeout):
            """记录模拟请求并返回一条图片描述。"""
            payloads.append(json.loads(body))
            return b'{"choices":[{"message":{"content":"red"}}]}'

        model = CompatibleModel(
            "vision", "https://example.test/v1", native_vision=True, transport=transport
        )
        vision = Vision(model)
        self.assertIn("red", await vision.prepare("看看", pictures))
        self.assertIn("red", await vision.prepare("再看看", pictures))
        self.assertEqual(len(payloads), 1)
        part = payloads[0]["messages"][0]["content"][1]
        self.assertTrue(part["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(
            ModelMessage("user", "文字", images=pictures).to_wire()["content"], "文字"
        )

        def failure(*args):
            """模拟描述服务超时。"""
            raise ModelError("timeout")

        unavailable = Vision(
            CompatibleModel("vision", "https://example.test", transport=failure)
        )
        self.assertIn("识别暂不可用", await unavailable.prepare("", pictures))

"""验证图片内容校验、缓存和原生图像消息。"""

import asyncio
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image

from kamten.media.images import PictureCache, decode_picture
from kamten.media.vision import Vision
from kamten.models.client import CompatibleModel, ModelError, ModelMessage, ModelResult


def sample(color: str = "red") -> bytes:
    """生成指定颜色的内存 PNG，默认红色用于尺寸和格式断言。"""
    output = BytesIO()
    Image.new("RGB", (12, 9), color).save(output, format="PNG")
    return output.getvalue()


class GatedCaptioner:
    """要求至少两张图片同时进入请求后才放行的描述替身。"""

    def __init__(self, captions: dict[str, str]) -> None:
        """保存摘要到说明的映射并初始化并发观测状态。"""
        self.captions = captions
        self.calls = 0
        self.active = 0
        self.peak = 0
        self._release = asyncio.Event()

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """登记活动请求，达到两张时放行；串行调用会等待超时而暴露问题。"""
        picture = messages[-1].images[0]
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active >= 2:
            self._release.set()
        await asyncio.wait_for(self._release.wait(), timeout=1)
        self.active -= 1
        return ModelResult(ModelMessage("assistant", self.captions[picture.digest]))


class TimedCaptioner:
    """用短暂等待记录逐张串行调用的最大并发数。"""

    def __init__(self, captions: dict[str, str], delay: float = 0.005) -> None:
        """保存说明映射和每张图片的等待秒数。"""
        self.captions = captions
        self.delay = delay
        self.calls = 0
        self.active = 0
        self.peak = 0

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """记录活动请求数，等待后返回对应图片的说明。"""
        picture = messages[-1].images[0]
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(self.delay)
        self.active -= 1
        return ModelResult(ModelMessage("assistant", self.captions[picture.digest]))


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

    async def test_parallel_caption_preserves_order_and_deduplicates(self):
        """验证多张不同图片并发描述，响应顺序和引用顺序一致且重复图片只调用一次。"""
        pictures = tuple(
            decode_picture(sample(color)) for color in ("red", "green", "red")
        )
        captions = {
            pictures[0].digest: "红色",
            pictures[1].digest: "绿色",
        }
        captioner = GatedCaptioner(captions)
        prepared = await Vision(captioner).prepare("", pictures)
        self.assertEqual(captioner.calls, 2)
        self.assertGreaterEqual(captioner.peak, 2)
        self.assertTrue(prepared.endswith("红色；绿色；红色"))

    async def test_serial_mode_keeps_previous_order(self):
        """验证对照开关关闭并发，仍然逐张请求并按输入顺序生成参考说明。"""
        pictures = tuple(decode_picture(sample(color)) for color in ("red", "green"))
        captions = {pictures[0].digest: "红色", pictures[1].digest: "绿色"}
        captioner = TimedCaptioner(captions)
        prepared = await Vision(captioner, parallel=False).prepare("", pictures)
        self.assertEqual(captioner.calls, 2)
        self.assertEqual(captioner.peak, 1)
        self.assertTrue(prepared.endswith("红色；绿色"))

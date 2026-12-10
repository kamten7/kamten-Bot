"""为文生图和参考图编辑提供统一接口及离线替身。"""

import asyncio
import base64
import hashlib
import json
from collections.abc import Mapping
from io import BytesIO
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener
from uuid import uuid4

from PIL import Image, ImageDraw, ImageOps

from kamten.media.images import MAX_BYTES, Picture
from kamten.models.client import NoRedirects, chat_endpoint


class ImageProvider(Protocol):
    """约定生成或编辑图片时使用的统一接口。"""

    async def create(self, prompt: str, reference: Picture | None) -> bytes:
        """根据提示和可选参考图返回图片字节。"""
        ...


class OfflineImageProvider:
    """生成带离线标识的确定性预览，供本地流程验证。"""

    async def create(self, prompt: str, reference: Picture | None) -> bytes:
        """生成色块预览，或将参考图转为带色调的预览。"""
        digest = hashlib.sha256(prompt.encode()).digest()
        source = Image.new("RGB", (640, 400), tuple(digest[:3]))
        if reference:
            with Image.open(BytesIO(reference.preview)) as image:
                source = ImageOps.colorize(image.convert("L"), "#202631", "#f5d7aa")
        draw = ImageDraw.Draw(source)
        draw.rectangle(
            (0, 0, min(source.width, 124), min(source.height, 26)), fill="#17212a"
        )
        draw.text((4, 3), "OFFLINE PREVIEW", fill="#ffffff")
        output = BytesIO()
        source.save(output, format="PNG")
        return output.getvalue()


class RemoteImageProvider:
    """连接支持内联图片响应的 OpenAI 兼容图像服务。"""

    def __init__(self, base: str, model: str, key: str) -> None:
        """验证服务地址，并保存请求所需的模型和鉴权信息。"""
        self._base = chat_endpoint(base).removesuffix("/chat/completions")
        self._model = model
        self._key = key

    def _body(self, prompt: str, reference: Picture | None) -> tuple[str, str, bytes]:
        """生成文生图 JSON 或带参考图的表单请求。"""
        if reference is None:
            body = json.dumps({"model": self._model, "prompt": prompt, "n": 1}).encode()
            return "/images/generations", "application/json", body
        boundary = "kamten-" + uuid4().hex
        parts = []
        for key, value in (("model", self._model), ("prompt", prompt), ("n", "1")):
            parts.append(
                (
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                ).encode()
            )
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="reference.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'
            ).encode()
            + reference.preview
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        return (
            "/images/edits",
            f"multipart/form-data; boundary={boundary}",
            b"".join(parts),
        )

    def _request(self, path: str, content_type: str, body: bytes) -> bytes:
        """发送请求并解析限制大小的内联结果，不跟随重定向。"""
        headers = {"Content-Type": content_type}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        request = Request(self._base + path, data=body, headers=headers, method="POST")
        maximum = MAX_BYTES * 2
        try:
            with build_opener(NoRedirects()).open(request, timeout=40) as response:
                raw = response.read(maximum + 1)
            if len(raw) > maximum:
                raise ValueError
            data = base64.b64decode(
                json.loads(raw)["data"][0]["b64_json"], validate=True
            )
            if not data or len(data) > MAX_BYTES:
                raise ValueError
            return data
        except TimeoutError:
            raise
        except HTTPError as exc:
            exc.close()
            raise ValueError("图像服务拒绝了请求") from None
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            URLError,
            OSError,
        ):
            raise ValueError("图像服务暂不可用或返回图片格式无效") from None

    async def create(self, prompt: str, reference: Picture | None) -> bytes:
        """在后台线程发送图像请求。"""
        return await asyncio.to_thread(self._request, *self._body(prompt, reference))


def configured_creator(env: Mapping[str, str]) -> ImageProvider:
    """读取独立的创作配置。未配置时使用本地预览。"""
    model = env.get("KAMTEN_IMAGE_MODEL", "").strip()
    base = env.get("KAMTEN_IMAGE_BASE_URL", "").strip()
    if not model and not base:
        return OfflineImageProvider()
    if not model or not base:
        raise ValueError("KAMTEN_IMAGE_MODEL 和 KAMTEN_IMAGE_BASE_URL 必须同时设置")
    return RemoteImageProvider(base, model, env.get("KAMTEN_IMAGE_API_KEY", ""))

"""校验本地图片，并生成可用于视觉模型的受限预览。"""

import asyncio
import base64
import hashlib
from collections import OrderedDict
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
IMAGE_BUDGET = 3


@dataclass(frozen=True, slots=True)
class Picture:
    """解码通过的图片及其可发送的压缩预览。"""

    # 原始字节的哈希，用于识别重复内容。
    digest: str
    # 图片解码后的格式名称。
    kind: str
    # 原图的宽和高，单位为像素。
    size: tuple[int, int]
    # 去除元数据后的 JPEG 预览。
    preview: bytes = field(repr=False)

    def data_url(self) -> str:
        """把预览编码成模型接口接受的内联图片。"""
        return "data:image/jpeg;base64," + base64.b64encode(self.preview).decode(
            "ascii"
        )


def read_file(
    path: Path, root: Path | None = None, *, max_bytes: int = MAX_BYTES
) -> bytes:
    """读取普通文件，指定根目录时拒绝越界和符号链接逃逸。"""
    try:
        real = path.resolve(strict=True)
        if not real.is_file() or (
            root is not None and not real.is_relative_to(root.resolve(strict=True))
        ):
            raise ValueError
        with real.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("无法读取允许范围内的文件") from None
    if not data or len(data) > max_bytes:
        raise ValueError("文件为空或超过大小限制")
    return data


def decode_picture(data: bytes) -> Picture:
    """按实际内容检查格式和像素，缩小并重新编码预览。"""
    if not data or len(data) > MAX_BYTES:
        raise ValueError("图片为空或超过大小限制")
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF")) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("图片像素过多")
            size, kind = image.size, image.format
            # GIF 取首帧。重新编码时不传入原图的元数据。
            preview = ImageOps.exif_transpose(image).convert("RGB")
            preview.thumbnail((1024, 1024))
            output = BytesIO()
            preview.save(output, format="JPEG", quality=84)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError):
        raise ValueError("图片格式无效或内容损坏") from None
    return Picture(hashlib.sha256(data).hexdigest(), kind, size, output.getvalue())


class PictureCache:
    """在进程内复用最近解码的图片，限制重复预取的开销。"""

    def __init__(self) -> None:
        """初始化按内容哈希保存的有限大小缓存。"""
        self._items: OrderedDict[str, Picture] = OrderedDict()

    async def load(self, path: Path, root: Path | None = None) -> Picture:
        """读取文件并复用同一字节内容的预览。"""
        data = await asyncio.to_thread(read_file, path, root)
        key = hashlib.sha256(data).hexdigest()
        if key not in self._items:
            self._items[key] = await asyncio.to_thread(decode_picture, data)
        self._items.move_to_end(key)
        if len(self._items) > 32:
            self._items.popitem(last=False)
        return self._items[key]

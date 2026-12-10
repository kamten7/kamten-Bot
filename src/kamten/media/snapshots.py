"""渲染由用户主动保存的近期群聊记录。"""

import os
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def render_snapshot(lines: tuple[str, ...]) -> bytes:
    """把最多 20 行近期文本排版成 PNG 图片。"""
    windows = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
    font = ImageFont.load_default(size=20)
    for name in (
        os.environ.get("KAMTEN_SNAPSHOT_FONT"),
        str(windows),
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "DejaVuSans.ttf",
    ):
        if name:
            try:
                font = ImageFont.truetype(name, 20)
                break
            except OSError:
                continue
    visible = lines[-20:]
    image = Image.new("RGB", (960, 72 + 34 * len(visible)), "#f5f4ee")
    draw = ImageDraw.Draw(image)
    draw.text((24, 16), "kamten-Bot · Chat snapshot", font=font, fill="#183633")
    for i, line in enumerate(visible):
        draw.text(
            (24, 54 + i * 34), " ".join(line.split())[:40], font=font, fill="#283537"
        )
    result = BytesIO()
    image.save(result, format="PNG")
    return result.getvalue()

"""验证表情标签匹配、冷却、反馈和引用清理。"""

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from kamten.media.archive import Archive
from kamten.media.stickers import StickerShelf
from kamten.memory.embedding import LocalEmbedder


class StickerTests(unittest.IsolatedAsyncioTestCase):
    """测试真实文件和本地目录数据库上的表情操作。"""

    async def test_scope_cooldown_feedback_and_cleanup(self):
        """验证一次性反馈及其他会话仍引用的文件不会被删。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sample.png"
            Image.new("RGB", (8, 8), "yellow").save(path)
            shelf = StickerShelf(Archive(Path(temp) / "library"), LocalEmbedder())
            item = shelf.import_file("one", path, "开心庆祝")
            shelf.import_file("two", path, "开心庆祝")
            self.assertIsNone(await shelf.pick("other", "开心"))
            self.assertEqual((await shelf.pick("one", "开心")).id, item.id)
            self.assertIsNone(await shelf.pick("one", "开心"))
            self.assertTrue(shelf.vote("one", item.id, 1))
            self.assertFalse(shelf.vote("one", item.id, 1))
            self.assertTrue(shelf.remove("one", item.id))
            self.assertTrue(item.path.exists())
            self.assertTrue(shelf.remove("two", item.id))
            self.assertFalse(item.path.exists())

"""验证媒体归档、转发分页及附件目录限制。"""

import tempfile
import unittest
from pathlib import Path

from kamten.channels.qq.media import QQMedia
from kamten.channels.qq.onebot import Event, Segment, Target
from kamten.media.archive import Archive
from kamten.media.vision import Vision


class GatewayStub:
    """模拟网关导出文件和返回转发内容。"""

    async def call(self, action, params):
        """返回示例分页内容或由用例指定的文件路径。"""
        if action == "get_forward_msg":
            return {"messages": [{"content": f"内容{i}"} for i in range(6)]}
        return {"file": params["file_id"]}


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    """在临时目录验证归档路径和可见性。"""

    async def test_media_scope_paging_and_paths(self):
        """验证群范围、转发第二页与附件的根目录约束。"""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "inbox"
            root.mkdir()
            (root / "ok.txt").write_text("allowed")
            (base / "other.txt").write_text("blocked")
            archive = Archive(base / "archive")
            media = QQMedia(GatewayStub(), root, Vision(), archive)
            target = Target(2, 3)
            event = Event(1, target, 1, (Segment("text", {"text": "hello"}),), 0)
            media.observe(event)
            self.assertTrue(
                (await media.snapshot(event.session)).startswith(b"\x89PNG")
            )
            self.assertTrue(archive.find(event.session, "snapshot", "hello"))
            self.assertFalse(archive.find("other", "snapshot", "hello"))
            forward = Event(1, target, 2, (Segment("forward", {"id": "test"}),), 0)
            self.assertEqual(await media.rich(forward, 2), "内容5")
            for name in ("ok.txt", "../other.txt"):
                incoming = Event(1, target, 3, (Segment("file", {"file_id": name}),), 0)
                self.assertEqual(
                    await media.attachment(incoming) is not None, name == "ok.txt"
                )
            await media.close()

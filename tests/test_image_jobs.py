"""验证图片生成、编辑、取消、超时和幂等执行。"""

import asyncio
import tempfile
import unittest
from pathlib import Path

from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider, RemoteImageProvider
from kamten.media.images import decode_picture
from kamten.media.jobs import ImageJobs


class WaitingProvider:
    """模拟等待外部服务响应的提供者。"""

    async def create(self, prompt, reference):
        """保持等待，直到测试触发取消或超时。"""
        await asyncio.Future()


class JobsTests(unittest.IsolatedAsyncioTestCase):
    """覆盖作业状态及实际归档图片。"""

    async def test_generation_edit_replay_and_isolation(self):
        """验证生成、编辑、重复编号和跨会话隔离。"""
        with tempfile.TemporaryDirectory() as local:
            jobs = ImageJobs(Archive(Path(local)), OfflineImageProvider())
            first = await jobs.run("a", "result", "色板")
            self.assertEqual(first.state, "done")
            self.assertEqual(first, await jobs.run("a", "result", "色板"))
            self.assertIsNone(jobs.status("b", "result"))
            with self.assertRaises(ValueError):
                await jobs.run("a", "result", "不同")
            source = decode_picture(first.output.read_bytes())
            edit = await jobs.run("a", "edit", "暖色", source)
            self.assertEqual(edit.state, "done")
            self.assertNotEqual(first.output, edit.output)
            path, content_type, body = RemoteImageProvider(
                "https://example.test/v1", "sample", ""
            )._body("编辑", source)
            self.assertEqual(path, "/images/edits")
            self.assertIn("multipart/form-data", content_type)
            self.assertIn(source.preview, body)

    async def test_timeout_and_cancel(self):
        """验证超时和取消不会留下成功产物。"""
        with tempfile.TemporaryDirectory() as local:
            archive = Archive(Path(local))
            timer = ImageJobs(archive, WaitingProvider(), timeout=0.02)
            self.assertEqual((await timer.run("a", "timeout", "draw")).state, "timeout")
            jobs = ImageJobs(archive, WaitingProvider())
            task = asyncio.create_task(jobs.run("a", "cancel", "draw"))
            await asyncio.sleep(0)
            self.assertTrue(jobs.cancel("a", "cancel"))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(jobs.status("a", "cancel").state, "cancelled")

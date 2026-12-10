"""验证 QQ 会话队列的顺序、去重与并行处理。"""

import asyncio
import unittest

from kamten.channels.qq.onebot import Event, Segment, Target
from kamten.channels.qq.queue import ChatQueue


def event(identifier, *, group=None, user=22, timestamp=100):
    """构造用于队列测试的 QQ 消息。"""
    return Event(
        11,
        Target(user, group),
        identifier,
        (Segment("text", {"text": str(identifier)}),),
        timestamp,
    )


class ChatQueueTests(unittest.IsolatedAsyncioTestCase):
    """覆盖群聊批次与私聊并发时的处理结果。"""

    async def test_group_batches_duplicates_and_late_replays(self):
        """验证冷启动过滤、批次排序、重复过滤和迟到消息处理。"""
        received = []

        async def handle(batch):
            """记录每批消息的编号顺序。"""
            received.append(tuple(item.message_id for item in batch))

        queue = ChatQueue(
            handle, debounce=0.01, wall_clock=lambda: 200, cold_start_grace=120
        )
        self.assertFalse(queue.submit(event(99, group=33, timestamp=79)))
        self.assertTrue(queue.submit(event(1, group=33, timestamp=101)))
        self.assertFalse(queue.submit(event(1, group=33, timestamp=101)))
        self.assertTrue(queue.submit(event(2, group=33, timestamp=100)))
        await asyncio.wait_for(queue.idle(), 1)
        self.assertEqual(received, [(2, 1)])
        self.assertFalse(queue.submit(event(2, group=33)))
        self.assertTrue(queue.submit(event(3, group=33, timestamp=99)))
        await asyncio.wait_for(queue.idle(), 1)
        self.assertEqual(received, [(2, 1), (3,)])

    async def test_same_private_chat_serialized_other_chat_keeps_running(self):
        """验证阻塞一个私聊时，其他会话仍可处理消息。"""
        release = asyncio.Event()
        started = asyncio.Event()
        other = asyncio.Event()
        received = []

        async def handle(batch):
            """通过可控制的等待模拟第一条消息尚未处理完成。"""
            identifier = batch[0].message_id
            received.append(identifier)
            if identifier == 1:
                started.set()
                await release.wait()
            if identifier == 3:
                other.set()

        queue = ChatQueue(handle, debounce=30, wall_clock=lambda: 100)
        try:
            queue.submit(event(1))
            await asyncio.wait_for(started.wait(), 1)
            queue.submit(event(2))
            queue.submit(event(3, user=44))
            await asyncio.wait_for(other.wait(), 1)
            self.assertEqual(received, [1, 3])
            release.set()
            await asyncio.wait_for(queue.idle(), 1)
            self.assertEqual(received, [1, 3, 2])
        finally:
            await queue.close()

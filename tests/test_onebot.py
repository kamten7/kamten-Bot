import asyncio
import json
import unittest

from kamten.channels.qq.onebot import (
    DeliveryUnknown,
    Gateway,
    GatewayUnavailable,
    read_event,
    read_segments,
)


class FakeSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()

    async def __aiter__(self):
        while (frame := await self.incoming.get()) is not None:
            yield json.dumps(frame)

    async def send(self, value):
        self.sent.put_nowait(json.loads(value))


def message(message_id=1):
    return {
        "post_type": "message",
        "message_type": "group",
        "self_id": 11,
        "user_id": 22,
        "group_id": 33,
        "message_id": message_id,
        "time": 100,
        "message": "[CQ:at,qq=11][CQ:reply,id=4]你好[CQ:image,file=demo][CQ:json,data={}]",
    }


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_normalizes_rich_segments_and_pokes(self):
        event = read_event(message())
        self.assertEqual(event.text, "你好")
        self.assertTrue(event.directed)
        self.assertEqual(
            [part.kind for part in event.parts],
            ["at", "reply", "text", "image", "json"],
        )
        self.assertEqual(read_segments("&#91;CQ:at,qq=11&#93;")[0].kind, "text")
        poke = read_event(
            {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "target_id": 11,
                "self_id": 11,
                "user_id": 22,
                "time": 100,
            }
        )
        self.assertEqual(poke.kind, "poke")
        self.assertIsNone(read_event({**message(), "message_id": True}))

    async def test_response_and_event_demultiplexing_with_disconnect(self):
        socket = FakeSocket()
        events = []
        gateway = Gateway()
        with self.assertRaises(GatewayUnavailable):
            await gateway.call("send_group_msg", {})
        reader = asyncio.create_task(gateway.serve(socket, events.append))
        try:
            await asyncio.sleep(0)
            pending = asyncio.create_task(
                gateway.call("send_group_msg", {"group_id": 33})
            )
            request = await asyncio.wait_for(socket.sent.get(), 1)
            socket.incoming.put_nowait(message())
            socket.incoming.put_nowait(
                {
                    "echo": request["echo"],
                    "retcode": 0,
                    "status": "ok",
                    "data": {"message_id": 6},
                }
            )
            self.assertEqual(await pending, {"message_id": 6})
            self.assertEqual(len(events), 1)

            missing = asyncio.create_task(gateway.call("send_group_msg", {}))
            second = await asyncio.wait_for(socket.sent.get(), 1)
            socket.incoming.put_nowait(None)
            with self.assertRaises(DeliveryUnknown) as failure:
                await missing
            self.assertEqual(failure.exception.echo, second["echo"])
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    def test_signed_message_id_is_preserved(self):
        self.assertEqual(read_event(message("-123")).message_id, -123)
        self.assertEqual(read_event(message(0)).message_id, 0)
        self.assertIsNone(read_event(message(False)))

    async def test_timeout_and_late_response_do_not_affect_next_call(self):
        socket = FakeSocket()
        gateway = Gateway(timeout=0.05)
        reader = asyncio.create_task(gateway.serve(socket, lambda event: None))
        try:
            await asyncio.sleep(0)
            pending = asyncio.create_task(gateway.call("send_group_msg", {}))
            expired = await asyncio.wait_for(socket.sent.get(), 1)
            with self.assertRaises(DeliveryUnknown) as failure:
                await pending
            self.assertEqual(failure.exception.echo, expired["echo"])

            later = asyncio.create_task(gateway.call("send_group_msg", {}))
            current = await asyncio.wait_for(socket.sent.get(), 1)
            socket.incoming.put_nowait(
                {"echo": expired["echo"], "retcode": 0, "status": "ok"}
            )
            socket.incoming.put_nowait(
                {"echo": current["echo"], "retcode": 1, "status": "async"}
            )
            with self.assertRaises(DeliveryUnknown) as deferred:
                await later
            self.assertEqual(deferred.exception.echo, current["echo"])
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

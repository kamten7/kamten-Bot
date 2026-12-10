"""用本地 WebSocket 验证 QQ 运行环境与重连处理。"""

import asyncio
import json
import unittest
from time import time

from websockets.asyncio.server import serve

from kamten.application.bootstrap import build_conversation
from kamten.channels.qq.runtime import load_qq_settings, run_qq


def message(number, text, *, group=False, directed=False):
    """构造模拟网关发来的私聊或群聊消息。"""
    parts = [{"type": "text", "data": {"text": text}}]
    if directed:
        parts.insert(0, {"type": "at", "data": {"qq": "11"}})
    payload = {
        "post_type": "message",
        "message_type": "group" if group else "private",
        "time": int(time()),
        "self_id": 11,
        "user_id": 22,
        "message_id": number,
        "message": parts,
    }
    if group:
        payload["group_id"] = 33
    return json.dumps(payload)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    """覆盖 QQ 接入配置和模拟网关上的完整会话。"""

    def test_requires_whitelist_and_protects_remote_connection(self):
        """验证白名单必填，并拒绝未加密的远程地址。"""
        env = {"KAMTEN_QQ_URL": "ws://127.0.0.1", "KAMTEN_QQ_SELF_ID": "11"}
        with self.assertRaisesRegex(ValueError, "白名单"):
            load_qq_settings(env)
        with self.assertRaisesRegex(ValueError, "wss"):
            load_qq_settings({**env, "KAMTEN_QQ_URL": "ws://example.test"})
        with self.assertRaisesRegex(ValueError, "KAMTEN_QQ_GROUPS"):
            load_qq_settings({**env, "KAMTEN_QQ_GROUPS": "33,x"})

    async def test_websocket_reconnect_and_duplicate_replay(self):
        """验证重新握手成功，重放消息不重复回复，群聊能正常合并处理。"""
        connected = 0
        requests = []
        headers = []
        finished = asyncio.Event()

        async def handler(socket):
            """模拟先正常应答再中断，并在下一次连接上重放消息。"""
            nonlocal connected
            connected += 1
            headers.append(socket.request.headers.get("Authorization"))
            first = message(1, "你好")
            await socket.send(first)
            if connected > 1:
                await socket.send(message(2, "前一句", group=True))
                await socket.send(message(2, "前一句", group=True))
                await socket.send(message(3, "后一句", group=True, directed=True))
            request = json.loads(await socket.recv())
            requests.append(request)
            await socket.send(
                json.dumps(
                    {
                        "echo": request["echo"],
                        "status": "ok",
                        "retcode": 0,
                        "data": {"message_id": 9},
                    }
                )
            )
            if connected > 1:
                finished.set()
                await socket.wait_closed()

        async with serve(handler, "127.0.0.1", 0) as service:
            port = service.sockets[0].getsockname()[1]
            settings = load_qq_settings(
                {
                    "KAMTEN_QQ_URL": f"ws://127.0.0.1:{port}",
                    "KAMTEN_QQ_SELF_ID": "11",
                    "KAMTEN_QQ_USERS": "22",
                    "KAMTEN_QQ_GROUPS": "33",
                    "KAMTEN_QQ_TOKEN": "placeholder",
                }
            )
            task = asyncio.create_task(
                run_qq(
                    settings,
                    build_conversation(None, max_rounds=4, timeout=5),
                    switch_model=lambda: False,
                    reconnect_delay=0.01,
                    debounce=0.02,
                )
            )
            try:
                await asyncio.wait_for(finished.wait(), 5)
                await asyncio.sleep(0.05)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(headers, ["Bearer placeholder", "Bearer placeholder"])
        self.assertEqual(
            [request["action"] for request in requests],
            ["send_private_msg", "send_group_msg"],
        )
        text = requests[-1]["params"]["message"][-1]["data"]["text"]
        self.assertEqual(text.count("前一句"), 1)
        self.assertIn("后一句", text)

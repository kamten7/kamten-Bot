"""验证流式回复的解析、回调、工具循环和网页事件流。"""

import json
import unittest

from httpx import ASGITransport, AsyncClient

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import (
    Conversation,
    IncomingMessage,
    MemoryStore,
)
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
from kamten.media.vision import Vision
from kamten.models.client import (
    CompatibleModel,
    ModelError,
    ModelMessage,
    ModelResult,
    StreamFinished,
    TextDelta,
    ToolCall,
    Usage,
)
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions

HEADERS = {"X-Kamten-Request": "1"}


def panel_with(conversation, store, persona) -> WebPanel:
    """装配使用进程内历史的最小网页面板，本轮不涉及图片作业。"""
    return WebPanel(
        WebHistory(None),
        store,
        conversation,
        persona,
        Vision(),
        offline=True,
        journal=None,
        search=None,
        jobs=None,
    )


def frames(text: str) -> list[tuple[str, dict]]:
    """把事件流文本解析成事件名和数据，用于断言下发内容。"""
    events = []
    name, data = "message", []
    for line in text.splitlines():
        if not line:
            if data:
                events.append((name, json.loads("\n".join(data))))
            name, data = "message", []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    return events


class StreamedModel:
    """按轮次返回预设增量和完整结果，用来替代真实模型。"""

    name = "streamed"

    def __init__(self, *rounds):
        """准备每一轮的增量列表和最终结果。"""
        self.rounds = iter(rounds)
        self.requests = []

    async def stream(self, messages, tools=()):
        """先逐段产出正文，再给出与正文等价的完整结果。"""
        self.requests.append((messages, tools))
        chunks, result = next(self.rounds)
        for chunk in chunks:
            yield TextDelta(chunk)
        yield StreamFinished(result)


def reply_of(text: str, calls=()) -> ModelResult:
    """构造一条带正文和工具调用的模型结果。"""
    return ModelResult(ModelMessage("assistant", text, calls), Usage(3, 2))


class CompatibleStreamTests(unittest.IsolatedAsyncioTestCase):
    """验证兼容接口流式帧的解析与错误处理。"""

    def model(self, *lines):
        """装配一个把预置行当作流式响应的客户端。"""

        async def transport(url, key, body, timeout):
            """逐个产出预置的 data 行。"""
            request = json.loads(body)
            self.assertTrue(request["stream"])
            for line in lines:
                yield line

        return CompatibleModel(
            "test", "https://example.test/v1", stream_transport=transport
        )

    async def collect(self, model):
        """收集增量并返回结束结果。"""
        chunks, finished = [], None
        async for event in model.stream((ModelMessage("user", "你好"),)):
            if isinstance(event, TextDelta):
                chunks.append(event.text)
            else:
                finished = event.result
        return chunks, finished

    async def test_merges_text_and_split_tool_arguments(self):
        """验证正文逐段下发，工具参数按 index 拼接后还原为完整调用。"""
        model = self.model(
            'data: {"choices":[{"delta":{"content":"你"}}]}',
            'data: {"choices":[{"delta":{"content":"好"}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
            '"function":{"name":"lookup","arguments":"{\\"a\\""}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":":1}"}}]}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}',
            "data: [DONE]",
        )
        chunks, result = await self.collect(model)
        self.assertEqual(chunks, ["你", "好"])
        self.assertEqual(result.message.content, "你好")
        self.assertEqual(result.message.calls, (ToolCall("c1", "lookup", '{"a":1}'),))
        self.assertEqual(result.usage, Usage(5, 2))

    async def test_rejects_malformed_and_empty_streams(self):
        """验证坏帧和没有正文的响应都按无效响应中止。"""
        with self.assertRaisesRegex(ModelError, "invalid_response"):
            await self.collect(self.model("data: {不是 JSON"))
        with self.assertRaisesRegex(ModelError, "invalid_response"):
            await self.collect(self.model("data: [DONE]"))
        with self.assertRaisesRegex(ModelError, "invalid_response"):
            await self.collect(
                self.model('data: {"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}')
            )

    async def test_accepts_wrapped_whole_message(self):
        """验证服务端忽略 stream 参数时，整段消息仍按一次下发解析。"""
        body = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "function": {"name": "lookup", "arguments": "{}"},
                                },
                                {
                                    "id": "c2",
                                    "function": {"name": "other", "arguments": "{}"},
                                },
                            ],
                        }
                    }
                ]
            }
        )
        chunks, result = await self.collect(self.model("data: " + body))
        self.assertEqual(chunks, [])
        self.assertEqual([call.id for call in result.message.calls], ["c1", "c2"])
        self.assertEqual(
            [call.name for call in result.message.calls], ["lookup", "other"]
        )

        text_body = json.dumps({"choices": [{"message": {"content": "你好"}}]})
        chunks, result = await self.collect(self.model("data: " + text_body))
        self.assertEqual(chunks, ["你好"])
        self.assertEqual(result.message.content, "你好")

    async def test_normalizes_missing_tool_id(self):
        """验证只有参数片段、没有编号和名称时不会拼出非法调用。"""
        model = self.model(
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"name":"lookup","arguments":"{}"}}]}}]}'
        )
        with self.assertRaisesRegex(ModelError, "invalid_response"):
            await self.collect(model)


class ToolLoopStreamTests(unittest.IsolatedAsyncioTestCase):
    """验证流式工具循环的顺序和落库文本。"""

    async def test_streams_preamble_then_tool_round_then_answer(self):
        """验证第一轮正文先行下发，工具结果进入下一轮，最终正文随后到达。"""
        runner = StreamedModel(
            (
                ["先查一下"],
                reply_of("先查一下", (ToolCall("a", "count_text", '{"text":"你好"}'),)),
            ),
            (["两个", "字符"], reply_of("两个字符")),
        )
        loop = ToolLoop(
            runner,
            builtin_tools(),
            lambda: frozenset({"count_text"}),
            max_rounds=3,
        )
        chunks = [chunk async for chunk in loop.stream(())]
        self.assertEqual(chunks, ["先查一下", "两个", "字符"])
        self.assertEqual(len(runner.requests), 2)
        self.assertEqual(runner.requests[1][0][-1].tool_call_id, "a")

    async def test_stream_respects_round_budget(self):
        """验证流式模式下最后一轮仍调用工具时按预算中止。"""
        call = ToolCall("a", "count_text", '{"text":"x"}')
        runner = StreamedModel(
            ([], reply_of("", (call,))),
            ([], reply_of("", (call,))),
        )
        loop = ToolLoop(runner, builtin_tools(), lambda: frozenset({"count_text"}))
        with self.assertRaisesRegex(ModelError, "duplicate_tool_call"):
            [chunk async for chunk in loop.stream(())]


class ConversationDeltaTests(unittest.IsolatedAsyncioTestCase):
    """验证会话层只落库最终回答，同时把增量交给调用方。"""

    async def test_deltas_are_forwarded_and_answer_persisted(self):
        """验证回调按顺序收到增量，历史中保存的是拼接后的完整回复。"""
        model = ToolLoop(
            StreamedModel((["你", "好"], reply_of("你好"))),
            builtin_tools(),
            lambda: frozenset(),
        )
        store = MemoryStore()
        # 会话层按约定接收工具循环产出的文本片段，这里保留真实组装方式。
        conversation = Conversation(model, store)
        seen = []

        async def emit(chunk: str) -> None:
            """记录收到的每一段正文。"""
            seen.append(chunk)

        reply = await conversation.reply(
            IncomingMessage("s", "打个招呼"), on_delta=emit
        )
        self.assertEqual(seen, ["你", "好"])
        self.assertEqual(reply.message.text, "你好")
        history = await store.load("s")
        self.assertEqual([item.text for item in history], ["打个招呼", "你好"])


class WebStreamTests(unittest.IsolatedAsyncioTestCase):
    """验证网页事件流的帧结构和完整结果。"""

    async def test_stream_endpoint_emits_delta_and_done(self):
        """验证流式接口按事件类型下发正文，结束帧携带完整响应。"""
        store = MemoryStore()
        persona = Persona(PersonaOptions(), MemoryEnergyStore())
        conversation = build_conversation(
            None, max_rounds=4, timeout=10, store=store, persona=persona
        )
        panel = panel_with(conversation, store, persona)
        async with AsyncClient(
            transport=ASGITransport(app=create_app(panel)),
            base_url="http://127.0.0.1",
        ) as client:
            thread = (await client.post("/api/threads", headers=HEADERS)).json()
            async with client.stream(
                "POST",
                f"/api/threads/{thread['id']}/messages/stream",
                data={"text": "你好"},
                headers=HEADERS,
            ) as response:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    response.headers["content-type"].startswith("text/event-stream")
                )
                body = "".join([part async for part in response.aiter_text()])
        events = frames(body)
        kinds = [name for name, _ in events]
        self.assertIn("delta", kinds)
        self.assertEqual(kinds[-1], "done")
        text = "".join(payload["text"] for name, payload in events if name == "delta")
        self.assertIn("你好", text)
        done = events[-1][1]
        self.assertEqual(done["reply"]["text"], text)
        self.assertEqual(done["thread"]["id"], thread["id"])

    async def test_stream_endpoint_rejects_empty_message(self):
        """验证空消息不会开始事件流，仍按普通错误返回。"""
        store = MemoryStore()
        persona = Persona(PersonaOptions(), MemoryEnergyStore())
        conversation = build_conversation(
            None, max_rounds=4, timeout=10, store=store, persona=persona
        )
        panel = panel_with(conversation, store, persona)
        async with AsyncClient(
            transport=ASGITransport(app=create_app(panel)),
            base_url="http://127.0.0.1",
        ) as client:
            thread = (await client.post("/api/threads", headers=HEADERS)).json()
            response = await client.post(
                f"/api/threads/{thread['id']}/messages/stream",
                data={"text": "   "},
                headers=HEADERS,
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

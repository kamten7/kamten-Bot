"""验证调试轨迹的脱敏、轮次聚合、只读面板与反馈追溯。"""

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import MemoryStore, Message, Role
from kamten.channels.web.debug import (
    DebugView,
    FeedbackRequest,
    configured_export,
    configured_retention,
)
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import create_app
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.models.client import ModelMessage, ModelResult, ToolCall
from kamten.observability.trace import (
    MemoryTrace,
    PostgresTrace,
    TraceEvent,
    build_turns,
    end_trace,
    mask,
    redact,
    start_trace,
)
from kamten.persona.energy import MemoryEnergyStore, Persona, PersonaOptions
from workshop_fixture import isolated_workshop

HEADERS = {"X-Kamten-Request": "1"}
DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")
USER = (Message("user", Role.USER, "统计字符", datetime.now(UTC)),)


class ScriptedModel:
    """按固定顺序输出模型消息，用于触发一次工具调用。"""

    name = "scripted"

    def __init__(self, *messages):
        """准备模型回复序列。"""
        self.messages = iter(messages)

    async def complete(self, messages, tools=()):
        """忽略输入并返回下一条预设消息。"""
        return ModelResult(next(self.messages))


def build_panel(*, export_enabled: bool = True):
    """组装离线的工作台、内存轨迹和调试面板。"""
    store = MemoryStore()
    persona = Persona(PersonaOptions(), MemoryEnergyStore())
    trace = MemoryTrace()
    conversation = build_conversation(
        None, max_rounds=4, timeout=10, store=store, persona=persona, trace=trace
    )
    history = WebHistory(None)
    debug = DebugView(
        history,
        store,
        None,
        None,
        trace,
        retention_days=3,
        export_enabled=export_enabled,
    )
    jobs = ImageJobs(Archive(Path(tempfile.mkdtemp())), OfflineImageProvider())
    panel = WebPanel(
        history,
        store,
        conversation,
        persona,
        Vision(),
        offline=True,
        journal=None,
        search=None,
        jobs=jobs,
        debug=debug,
    )
    return panel, trace


class RedactionTests(unittest.TestCase):
    """验证导出前统一使用的脱敏规则。"""

    def test_secrets_are_masked_and_text_is_truncated(self):
        """确认常见密钥、连接地址和超长文本不会原样导出。"""
        cleaned = redact(
            "token=abc123 sk-abcdefghijklmn Bearer abc.def.ghi "
            "postgresql://user:pass@example.test/db " + "长" * 400
        )
        self.assertNotIn("abc123", cleaned)
        self.assertNotIn("sk-abcdefghijklmn", cleaned)
        self.assertNotIn("abc.def.ghi", cleaned)
        self.assertNotIn("user:pass", cleaned)
        self.assertIn("已脱敏", cleaned)
        self.assertLessEqual(len(cleaned), 240)
        self.assertTrue(cleaned.endswith("…"))

    def test_nested_detail_keeps_shape_without_secrets(self):
        """确认嵌套对象仍然可读，但敏感字段已替换。"""
        detail = mask(
            {
                "api_key": "sk-1234567890abcdef",
                "note": "正常说明",
                "prompt_tokens": 12,
                "items": [{"password": "hunter2"}],
            }
        )
        self.assertEqual(detail["note"], "正常说明")
        self.assertEqual(detail["prompt_tokens"], 12)
        self.assertNotIn("1234567890", json.dumps(detail, ensure_ascii=False))
        self.assertNotIn("hunter2", json.dumps(detail, ensure_ascii=False))

    def test_retention_and_export_switches_use_defaults_for_invalid_values(self):
        """确认配置读取对非法值有界回退。"""
        self.assertEqual(configured_retention({"KAMTEN_TRACE_RETENTION_DAYS": "x"}), 7)
        self.assertEqual(
            configured_retention({"KAMTEN_TRACE_RETENTION_DAYS": "999"}), 90
        )
        self.assertEqual(configured_retention({"KAMTEN_TRACE_RETENTION_DAYS": "0"}), 1)
        self.assertFalse(configured_export({"KAMTEN_DEBUG_EXPORT": "off"}))
        self.assertTrue(configured_export({}))


class TraceTests(unittest.IsolatedAsyncioTestCase):
    """覆盖内存轨迹的轮次聚合、工具记录和保留期清理。"""

    async def test_memory_turns_group_and_purge(self):
        """确认同一轮事件合并，过期事件在清理后消失。"""
        trace = MemoryTrace()
        now = datetime.now(UTC)
        await trace.record(TraceEvent("scope", "one", "turn", "start", {}, now))
        await trace.record(
            TraceEvent("scope", "one", "stop", "answered", {"reply_chars": 3}, now)
        )
        await trace.record(
            TraceEvent("scope", "old", "turn", "start", {}, now - timedelta(days=10))
        )
        turns = await trace.turns("scope")
        self.assertEqual([turn["turn_id"] for turn in turns], ["old", "one"])
        self.assertEqual(turns[-1]["status"], "answered")
        self.assertEqual(await trace.purge(now - timedelta(days=1)), 1)
        self.assertEqual(await trace.count(), 2)

    async def test_tool_loop_records_masked_tool_trace(self):
        """确认工具调用写入轨迹时参数会脱敏。"""
        trace = MemoryTrace()
        model = ScriptedModel(
            ModelMessage(
                "assistant",
                calls=(
                    ToolCall(
                        "call-1", "count_text", '{"text":"密码 sk-1234567890abcdef"}'
                    ),
                ),
            ),
            ModelMessage("assistant", "完成"),
        )
        tool_loop = ToolLoop(
            model,
            builtin_tools(),
            lambda: frozenset({"count_text"}),
            max_rounds=2,
        )
        token = start_trace(trace, "scope", "turn")
        try:
            self.assertEqual(await tool_loop.respond(USER), "完成")
        finally:
            end_trace(token)
        turns = await trace.turns("scope")
        events = turns[0]["events"]
        self.assertEqual(
            [event["phase"] for event in events],
            ["round", "model", "tool", "round", "model"],
        )
        self.assertEqual(events[2]["status"], "ok")
        self.assertNotIn("sk-1234567890abcdef", json.dumps(events, ensure_ascii=False))

    def test_build_turns_marks_unfinished_turn_running(self):
        """确认缺少结束事件的轮次仍显示为进行中。"""
        now = datetime.now(UTC)
        events = [
            TraceEvent("s", "t", "turn", "start", {}, now),
            TraceEvent("s", "t", "round", "request", {}, now),
        ]
        self.assertEqual(build_turns(events, 5)[0]["status"], "running")


class DebugPanelTests(unittest.IsolatedAsyncioTestCase):
    """通过本机 HTTP 请求验证面板、导出和反馈契约。"""

    async def test_panel_export_and_feedback(self):
        """确认消息与轨迹脱敏、导出可追溯且反馈只能关联本会话样本。"""
        panel, _trace = build_panel()
        async with AsyncClient(
            transport=ASGITransport(app=create_app(panel, serve_assets=True)),
            base_url="http://127.0.0.1",
        ) as client:
            script = await client.get("/assets/debug.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("debug-thread", script.text)
            first = (await client.post("/api/threads", headers=HEADERS)).json()
            second = (await client.post("/api/threads", headers=HEADERS)).json()
            response = await client.post(
                f"/api/threads/{first['id']}/messages",
                data={"text": "你好 token=supersecret123", "request_key": "debug-1"},
                headers=HEADERS,
            )
            self.assertEqual(response.status_code, 200, response.text)
            summary = (await client.get("/api/debug/summary")).json()
            self.assertEqual(summary["retention_days"], 3)
            self.assertGreaterEqual(summary["trace_count"], 4)
            detail = (await client.get(f"/api/debug/threads/{first['id']}")).json()
            self.assertEqual(len(detail["messages"]), 2)
            self.assertNotIn("supersecret123", json.dumps(detail, ensure_ascii=False))
            phases = [
                event["phase"] for turn in detail["turns"] for event in turn["events"]
            ]
            for phase in ("turn", "round", "model", "stop"):
                self.assertIn(phase, phases)
            exported = await client.get(f"/api/debug/threads/{first['id']}/export")
            sample = exported.json()
            self.assertEqual(exported.status_code, 200, exported.text)
            self.assertRegex(sample["digest"], r"^[0-9a-f]{64}$")
            self.assertNotIn("supersecret123", json.dumps(sample, ensure_ascii=False))
            feedback = await client.post(
                "/api/debug/feedback",
                json={
                    "thread_id": first["id"],
                    "digest": sample["digest"],
                    "note": "工具顺序符合预期",
                },
                headers=HEADERS,
            )
            self.assertEqual(feedback.status_code, 201, feedback.text)
            after = (await client.get(f"/api/debug/threads/{first['id']}")).json()
            self.assertEqual(len(after["feedback"]), 1)
            self.assertEqual(after["feedback"][0]["digest"], sample["digest"])
            unknown = await client.post(
                "/api/debug/feedback",
                json={
                    "thread_id": first["id"],
                    "digest": "0" * 64,
                    "note": "没有对应样本",
                },
                headers=HEADERS,
            )
            self.assertEqual(unknown.status_code, 409)
            cross = await client.post(
                "/api/debug/feedback",
                json={
                    "thread_id": second["id"],
                    "digest": sample["digest"],
                    "note": "跨会话标注",
                },
                headers=HEADERS,
            )
            self.assertEqual(cross.status_code, 409)
            self.assertEqual(
                (await client.post("/api/debug/feedback", json={})).status_code, 403
            )

    async def test_export_can_be_disabled(self):
        """确认关闭导出后仍然只能查看，导出接口明确拒绝。"""
        panel, _trace = build_panel(export_enabled=False)
        async with AsyncClient(
            transport=ASGITransport(app=create_app(panel)),
            base_url="http://127.0.0.1",
        ) as client:
            thread = (await client.post("/api/threads", headers=HEADERS)).json()
            summary = (await client.get("/api/debug/summary")).json()
            self.assertFalse(summary["export_enabled"])
            response = await client.get(f"/api/debug/threads/{thread['id']}/export")
            self.assertEqual(response.status_code, 403)


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class PostgresTraceTests(unittest.IsolatedAsyncioTestCase):
    """验证持久轨迹、导出摘要和反馈在重启后仍可追溯。"""

    async def test_trace_export_feedback_and_retention(self):
        """确认轨迹写入数据库、导出摘要可校验、过期事件会被清理。"""
        async with isolated_workshop(DB) as pool:
            history = WebHistory(pool)
            store = MemoryStore()
            trace = PostgresTrace(pool)
            debug = DebugView(
                history, store, None, None, trace, pool=pool, retention_days=7
            )
            thread = await history.create()
            now = datetime.now(UTC)
            await trace.record(
                TraceEvent(thread.scope, "turn-1", "turn", "start", {}, now)
            )
            await trace.record(
                TraceEvent(
                    thread.scope,
                    "turn-old",
                    "turn",
                    "start",
                    {},
                    now - timedelta(days=9),
                )
            )
            self.assertEqual(
                [turn["turn_id"] for turn in await trace.turns(thread.scope)],
                ["turn-old", "turn-1"],
            )
            sample = await debug.export(thread.id)
            self.assertRegex(sample["digest"], r"^[0-9a-f]{64}$")
            saved = await debug.feedback(
                FeedbackRequest(
                    thread_id=thread.id,
                    digest=sample["digest"],
                    note="持久化样本",
                )
            )
            self.assertTrue(saved["saved"])
            self.assertEqual(await debug.purge(), 1)
            self.assertEqual(await trace.count(), 1)
            self.assertEqual(
                await pool.fetchval("SELECT count(*) FROM kamten_debug_feedback"), 1
            )

"""验证精力、静默时间、主动接话冷却和追问取消。"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta

from kamten.application.conversation import (
    Conversation,
    IncomingMessage,
    MemoryStore,
)
from kamten.channels.qq.followup import FollowUps
from kamten.channels.qq.onebot import Event, Target
from kamten.persona.energy import (
    MemoryEnergyStore,
    Persona,
    PersonaOptions,
    load_persona,
)
from kamten.persona.prompt import STYLES, build_persona_prompt
from kamten.persona.relationship import stage_for


class EnergyTests(unittest.IsolatedAsyncioTestCase):
    """用固定时间覆盖角色策略，无需等待真实作息。"""

    async def test_energy_cooldown_and_quiet_time(self):
        """验证消耗、恢复和冷却发生在独立的会话范围内。"""
        clock = [datetime(2026, 1, 1, 14, tzinfo=UTC)]
        store = MemoryEnergyStore()
        agent = Persona(PersonaOptions("Kamten", True, 1), store, now=lambda: clock[0])
        self.assertTrue(await agent.permits_group("one", "大家怎么看？"))
        await agent.replied("one", True)
        self.assertFalse(await agent.permits_group("one", "大家怎么看？"))
        self.assertTrue(await agent.permits_group("two", "大家怎么看？"))
        clock[0] += timedelta(hours=2)
        self.assertTrue(await agent.permits_group("one", "大家怎么看？"))
        self.assertFalse(await agent.permits_group("one", "今天累了"))
        clock[0] = clock[0].replace(hour=23)
        self.assertFalse(await agent.permits_group("one", "大家怎么看？"))
        self.assertFalse(await agent.permits_followup("one"))
        hint = await agent.hint("one")
        self.assertIn("只保留结论和必要步骤", hint)
        self.assertIn("不主动开启新话题", hint)

    def test_optional_behavior_is_disabled_default(self):
        """验证默认不主动接话或追问，且拒绝非法等待时间。"""
        options = load_persona({})
        self.assertFalse(options.proactive)
        self.assertEqual(options.followup_seconds, 0)
        self.assertEqual(options.style, "companion")
        with self.assertRaisesRegex(ValueError, "KAMTEN_FOLLOWUP_SECONDS"):
            load_persona({"KAMTEN_FOLLOWUP_SECONDS": "-1"})

    def test_style_presets_share_duties_and_boundaries(self):
        """验证风格只影响身份与语气，职责和边界对所有风格一致。"""
        prompts = {key: build_persona_prompt("Kamten", key) for key in sorted(STYLES)}
        for key, text in prompts.items():
            with self.subTest(style=key):
                self.assertIn("职责", text)
                self.assertIn("边界", text)
                self.assertIn("current_time", text)
                self.assertIn("Kamten", text)
        self.assertEqual(len(set(prompts.values())), len(prompts))
        self.assertNotEqual(prompts["consultant"], prompts["crisp"])
        self.assertIn("陪伴型", prompts["companion"])
        self.assertIn("技术顾问", prompts["consultant"])
        self.assertIn("执行型", prompts["crisp"])
        self.assertIn("同伴", prompts["warm"])

    def test_unknown_style_falls_back_and_config_is_checked(self):
        """验证未知风格按默认处理，环境配置里的非法取值直接报错。"""
        self.assertIn("陪伴型", build_persona_prompt("Kamten", "unknown"))
        with self.assertRaisesRegex(ValueError, "KAMTEN_PERSONA_STYLE"):
            load_persona({"KAMTEN_PERSONA_STYLE": "funny"})
        options = load_persona({"KAMTEN_PERSONA_STYLE": "Crisp"})
        self.assertEqual(options.style, "crisp")

    def test_energy_only_shortens_words_not_reliability(self):
        """验证低精力只压缩篇幅，结论和下一步的要求仍然保留。"""
        compact = build_persona_prompt("Kamten", "consultant", compact=True)
        full = build_persona_prompt("Kamten", "consultant", compact=False)
        self.assertIn("不主动开启新话题", compact)
        self.assertIn("不能省略", compact)
        self.assertNotIn("不主动开启新话题", full)
        self.assertIn("完整推理", full)

    def test_relationship_stage_from_memories_and_days(self):
        """验证关系阶段由记忆条数和认识天数决定。"""
        now = datetime(2026, 1, 20, tzinfo=UTC)
        self.assertEqual(stage_for(0, None, now), "new")
        self.assertEqual(stage_for(2, now - timedelta(days=30), now), "new")
        self.assertEqual(stage_for(5, now - timedelta(days=2), now), "familiar")
        self.assertEqual(stage_for(12, now - timedelta(days=30), now), "close")
        self.assertEqual(stage_for(12, now - timedelta(days=1), now), "familiar")

    async def test_hint_includes_relationship_stage(self):
        """验证关系阶段写进提示词，越熟越少客套。"""

        class Close:
            """固定返回熟人阶段。"""

            async def stage(self, subject):
                """返回 close。"""
                return "close"

        clock = [datetime(2026, 1, 1, 14, tzinfo=UTC)]
        agent = Persona(
            PersonaOptions("Kamten"),
            MemoryEnergyStore(),
            relationship=Close(),
            now=lambda: clock[0],
        )
        hint = await agent.hint("one")
        self.assertIn("关系", hint)
        self.assertIn("比较熟", hint)

    async def test_hint_reaches_the_model_as_system_message(self):
        """验证会话把风格提示词作为系统消息注入，而不是拼进用户文本。"""
        seen = []

        class Recording:
            """记录模型收到的完整上下文。"""

            async def respond(self, messages):
                """保存消息角色和内容后返回固定回复。"""
                seen.append([(item.role, item.text) for item in messages])
                return "好的"

        clock = [datetime(2026, 1, 1, 14, tzinfo=UTC)]
        persona = Persona(
            PersonaOptions("Kamten", False, 0, "crisp"),
            MemoryEnergyStore(),
            now=lambda: clock[0],
        )
        conversation = Conversation(Recording(), MemoryStore(), persona=persona)
        await conversation.reply(IncomingMessage("s", "帮我看个问题"))
        roles = [role for role, _ in seen[0]]
        self.assertEqual(roles[0], "system")
        self.assertIn("职责", seen[0][0][1])
        self.assertIn("执行型", seen[0][0][1])
        self.assertEqual(seen[0][-1], ("user", "帮我看个问题"))

    async def test_new_input_cancels_followup_and_no_repeat(self):
        """验证同一私聊的旧追问被取消，当前消息至多追问一次。"""
        delivered = asyncio.Event()
        sent = []

        async def send(event, text):
            """记录追问对象并通知测试已发送。"""
            sent.append(event.message_id)
            delivered.set()

        async def permitted(scope):
            """在本用例中允许通过计时后的权限检查。"""
            return True

        first = Event(1, Target(2), 10, (), 0)
        second = Event(1, Target(2), 11, (), 0)
        timers = FollowUps(send, permitted)
        try:
            timers.observe(first)
            timers.schedule(first, 0.01)
            timers.observe(second)
            timers.schedule(second, 0.01)
            timers.schedule(second, 0.01)
            await asyncio.wait_for(delivered.wait(), 1)
            timers.schedule(second, 0.01)
            await asyncio.sleep(0.03)
            self.assertEqual(sent, [11])
        finally:
            await timers.close()

"""验证精力、静默时间、主动接话冷却和追问取消。"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta

from kamten.channels.qq.followup import FollowUps
from kamten.channels.qq.onebot import Event, Target
from kamten.persona.energy import (
    MemoryEnergyStore,
    Persona,
    PersonaOptions,
    load_persona,
)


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
        self.assertIn("简短", await agent.hint("one"))

    def test_optional_behavior_is_disabled_default(self):
        """验证默认不主动接话或追问，且拒绝非法等待时间。"""
        options = load_persona({})
        self.assertFalse(options.proactive)
        self.assertEqual(options.followup_seconds, 0)
        with self.assertRaisesRegex(ValueError, "KAMTEN_FOLLOWUP_SECONDS"):
            load_persona({"KAMTEN_FOLLOWUP_SECONDS": "-1"})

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

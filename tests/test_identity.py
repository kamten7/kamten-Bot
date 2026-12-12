"""验证会话范围到主体的映射，以及会话层如何使用主体。"""

import unittest

from kamten.application.conversation import (
    Conversation,
    IncomingMessage,
    MemoryContext,
    MemoryStore,
)
from kamten.identity.person import OWNER, is_shared, subject_for


class SubjectTests(unittest.TestCase):
    """覆盖本机入口共享、QQ 隔离和群聊判定。"""

    def test_local_entries_share_one_subject(self):
        """验证网页不同对话和命令行都属于同一个使用者。"""
        subjects = {
            subject_for("web:3f51b889"),
            subject_for("web:9b9eb648"),
            subject_for("cli:local"),
            subject_for("local"),
        }
        self.assertEqual(subjects, {OWNER})

    def test_qq_scopes_stay_separate(self):
        """验证 QQ 私聊和群聊各自稳定，不会并到本机使用者。"""
        private = "qq:10000:private:20001"
        group = "qq:10000:group:30001"
        self.assertEqual(subject_for(private), private)
        self.assertEqual(subject_for(group), group)
        self.assertNotEqual(subject_for(private), OWNER)
        self.assertNotEqual(subject_for(private), subject_for(group))

    def test_group_is_detected_as_shared(self):
        """验证群聊被标记为共享场合，私聊和本机入口不是。"""
        self.assertTrue(is_shared("qq:1:group:2"))
        self.assertFalse(is_shared("qq:1:private:2"))
        self.assertFalse(is_shared("web:abc"))


class WiringTests(unittest.IsolatedAsyncioTestCase):
    """验证会话层把会话和主体分别交给存储、记忆与角色。"""

    async def test_reply_passes_scope_and_subject(self):
        """验证消息按会话保存，记忆和精力按主体读写。"""
        calls = {}

        class Model:
            """返回固定回复。"""

            async def respond(self, messages):
                """记录输入并回复。"""
                calls["messages"] = [item.text for item in messages]
                return "在"

        class Memory:
            """记录记忆接口收到的两个键。"""

            async def prepare(self, scope, subject, text):
                """记录本轮键并返回空记忆。"""
                calls["prepare"] = (scope, subject)
                return MemoryContext()

            async def after_reply(self, scope, subject):
                """记录写回时使用的键。"""
                calls["after"] = (scope, subject)

        class Persona:
            """记录角色读取与精力写回的主体。"""

            async def hint(self, subject):
                """记录主体并返回空提示。"""
                calls["hint"] = subject
                return ""

            async def replied(self, subject, proactive):
                """记录主体和主动标记。"""
                calls["replied"] = (subject, proactive)

        store = MemoryStore()
        conversation = Conversation(Model(), store, memory=Memory(), persona=Persona())
        await conversation.reply(IncomingMessage("web:abc", "你好", "web"))
        self.assertEqual(calls["prepare"], ("web:abc", OWNER))
        self.assertEqual(calls["after"], ("web:abc", OWNER))
        self.assertEqual(calls["hint"], OWNER)
        self.assertEqual(calls["replied"], (OWNER, False))
        history = await store.load("web:abc")
        self.assertEqual([item.text for item in history], ["你好", "在"])

    async def test_qq_private_keeps_own_subject(self):
        """验证 QQ 私聊的记忆和精力写到自己名下，不共享本机记忆。"""
        seen = {}

        class Model:
            """返回固定回复。"""

            async def respond(self, messages):
                """直接回复。"""
                return "嗯"

        class Persona:
            """记录主体。"""

            async def hint(self, subject):
                """记录主体并返回空提示。"""
                seen["subject"] = subject
                return ""

            async def replied(self, subject, proactive):
                """精力写回不影响本用例。"""
                seen["replied"] = subject

        scope = "qq:10000:private:20001"
        conversation = Conversation(Model(), MemoryStore(), persona=Persona())
        await conversation.reply(IncomingMessage(scope, "在吗", "qq"))
        self.assertEqual(seen["subject"], scope)

"""通过正常会话入口验证主动记忆检索、任务发现与作用域隔离。"""

import json
import unittest
from types import SimpleNamespace

from kamten.agent.tools import builtin_tools
from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import IncomingMessage
from kamten.memory.search import recall_tools
from kamten.models.client import ModelMessage, ModelResult, ToolCall


class SearchStub:
    """记录检索主体，返回一条可核对的记忆。"""

    def __init__(self):
        """初始化查询记录。"""
        self.queries = []

    async def search(self, subject, query):
        """记录调用参数并返回固定的偏好记忆。"""
        self.queries.append((subject, query))
        return (
            SimpleNamespace(item=SimpleNamespace(kind="note", content="偏好短回答")),
        )


class TasksStub:
    """记录任务列表实际访问的会话。"""

    def __init__(self):
        """初始化会话访问记录。"""
        self.scopes = []

    async def recent(self, scope):
        """返回一项带结果的任务，供自然语言查询使用。"""
        self.scopes.append(scope)
        return (
            SimpleNamespace(
                id="a" * 32,
                state=SimpleNamespace(value="done"),
                prompt="整理投递计划",
                result="已整理三个待办",
            ),
        )


class ToolModel:
    """请求指定工具，再将工具结果作为文本返回。"""

    def __init__(self, name, arguments):
        """绑定工具名称和本次固定参数。"""
        self.name = name
        self.arguments = arguments

    async def complete(self, messages, tools=()):
        """核对工具已公开，执行结果到达后结束回复。"""
        if messages[-1].role == "tool":
            return ModelResult(ModelMessage("assistant", messages[-1].content))
        available = {item["function"]["name"] for item in tools}
        if self.name not in available:
            raise AssertionError("会话未挂载所需工具")
        return ModelResult(
            ModelMessage(
                "assistant",
                calls=(ToolCall("call-1", self.name, json.dumps(self.arguments)),),
            )
        )


class ConversationToolsTests(unittest.IsolatedAsyncioTestCase):
    """验证渠道共用入口与模型无法自行扩大读取范围。"""

    async def test_recall_shares_owner_and_isolates_qq(self):
        """本机新对话共享主体，QQ 私聊和群聊各自独立。"""
        search = SearchStub()
        conversation = build_conversation(
            ToolModel("search_memory", {"query": "回答偏好"}),
            max_rounds=3,
            timeout=5,
            search=search,
        )
        for scope in ("web:first", "web:second", "qq:1:private:2", "qq:1:group:3"):
            reply = await conversation.reply(IncomingMessage(scope, "我有什么偏好？"))
            payload = json.loads(reply.message.text)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["data"]["memories"][0]["content"], "偏好短回答")
        self.assertEqual(
            [subject for subject, _ in search.queries],
            ["owner", "owner", "qq:1:private:2", "qq:1:group:3"],
        )

    async def test_task_progress_without_identifier(self):
        """用户直接问进度时，工具能在当前会话发现任务及结果。"""
        tasks = TasksStub()
        conversation = build_conversation(
            ToolModel("list_tasks", {}), max_rounds=3, timeout=5, tasks=tasks
        )
        reply = await conversation.reply(
            IncomingMessage("web:tasks", "刚才的任务好了吗？")
        )
        payload = json.loads(reply.message.text)
        task = payload["data"]["tasks"][0]
        self.assertEqual(tasks.scopes, ["web:tasks"])
        self.assertEqual(task["state"], "done")
        self.assertEqual(task["excerpt"], "已整理三个待办")

    async def test_recall_rejects_subject_override_and_missing_context(self):
        """越权参数在执行前拒绝，缺少会话时不访问存储。"""
        search = SearchStub()
        tools = builtin_tools(*recall_tools(search))
        allowed = frozenset({"search_memory"})
        result = await tools.execute(
            ToolCall("override", "search_memory", '{"query":"偏好","subject":"other"}'),
            allowed,
        )
        self.assertEqual(result.status, "invalid_arguments")
        missing = await tools.execute(
            ToolCall("missing", "search_memory", '{"query":"偏好"}'), allowed
        )
        self.assertIn("error", missing.data)
        self.assertEqual(search.queries, [])

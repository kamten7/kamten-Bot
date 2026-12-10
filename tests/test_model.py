"""验证兼容模型的消息格式、错误映射和配置检查。"""

import json
import unittest

from kamten.models.client import (
    CompatibleModel,
    ModelError,
    ModelMessage,
    ToolCall,
    chat_endpoint,
    configured_model,
)


class CompatibleModelTests(unittest.IsolatedAsyncioTestCase):
    """在不连接外部模型的情况下验证客户端契约。"""

    async def test_encodes_tool_history_and_reads_usage(self):
        """验证发出的工具消息结构，以及回复中的工具调用和用量解析。"""

        def transport(url, key, body, timeout):
            """检查出站请求并返回包含工具调用与用量的模拟响应。"""
            self.assertEqual(url, "https://example.test/v1/chat/completions")
            self.assertEqual(key, "placeholder")
            request = json.loads(body)
            self.assertEqual(request["model"], "test-model")
            self.assertEqual(request["messages"][1]["tool_call_id"], "previous")
            self.assertEqual(request["tools"], [{"type": "function"}])
            return json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "next",
                                        "function": {
                                            "name": "lookup",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 3},
                }
            ).encode()

        model = CompatibleModel(
            "test-model", "https://example.test/v1", "placeholder", transport=transport
        )
        result = await model.complete(
            (
                ModelMessage(
                    "assistant", calls=(ToolCall("previous", "lookup", "{}"),)
                ),
                ModelMessage("tool", "{}", tool_call_id="previous"),
            ),
            ({"type": "function"},),
        )
        self.assertEqual(result.message.calls, (ToolCall("next", "lookup", "{}"),))
        self.assertEqual(result.usage.completion_tokens, 3)

    async def test_rejects_incomplete_response(self):
        """验证缺少候选消息的响应会被拒绝。"""
        model = CompatibleModel("test", "http://127.0.0.1", transport=lambda *_: b"{}")
        with self.assertRaisesRegex(ModelError, "invalid_response"):
            await model.complete((ModelMessage("user", "hello"),))

    def test_validates_model_configuration(self):
        """验证模型配置成对出现，并限制不安全的服务地址。"""
        self.assertIsNone(configured_model({}))
        with self.assertRaisesRegex(ValueError, "KAMTEN_BASE_URL"):
            configured_model({"KAMTEN_MODEL": "example"})
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            chat_endpoint("http://example.test/v1")
        with self.assertRaisesRegex(ValueError, "凭据"):
            chat_endpoint("https://user@example.test/v1")

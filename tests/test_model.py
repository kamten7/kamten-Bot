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
    async def test_encodes_tool_history_and_reads_usage(self):
        def transport(url, key, body, timeout):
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
        model = CompatibleModel("test", "http://127.0.0.1", transport=lambda *_: b"{}")
        with self.assertRaisesRegex(ModelError, "invalid_response"):
            await model.complete((ModelMessage("user", "hello"),))

    def test_validates_model_configuration(self):
        self.assertIsNone(configured_model({}))
        with self.assertRaisesRegex(ValueError, "KAMTEN_BASE_URL"):
            configured_model({"KAMTEN_MODEL": "example"})
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            chat_endpoint("http://example.test/v1")
        with self.assertRaisesRegex(ValueError, "凭据"):
            chat_endpoint("https://user@example.test/v1")

"""在没有配置远程模型时提供本地聊天和字符统计示例。"""

import json
from collections.abc import AsyncIterator

from kamten.models.client import (
    ModelMessage,
    ModelResult,
    StreamFinished,
    TextDelta,
    ToolCall,
)


class OfflineModel:
    """根据固定规则生成回复，供本地启动与测试使用。"""

    # 日志和模型接口可使用的离线模型名称。
    name = "offline"

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """读取最新消息，生成固定回复，或发起字符统计并解读其工具结果。"""
        latest = messages[-1]
        if latest.role == "tool":
            result = json.loads(latest.content or "{}")
            if result.get("status") == "ok" and "characters" in result.get("data", {}):
                answer = f"这段文字有 {result['data']['characters']} 个字符。"
            else:
                answer = "这次没能完成统计。可以换一段短一点的文字试试。"
        else:
            text = latest.content or ""
            example = text.removeprefix("统计字符：")
            if example != text and any(
                entry["function"]["name"] == "count_text" for entry in tools
            ):
                call = ToolCall(
                    "offline-count", "count_text", json.dumps({"text": example})
                )
                return ModelResult(ModelMessage("assistant", calls=(call,)))
            if text in {"你好", "嗨", "晚上好"}:
                answer = "你好，我在。今天想聊点什么？"
            else:
                answer = f"你提到了「{text}」。想先从哪一部分聊起？"
        return ModelResult(ModelMessage("assistant", answer))

    async def stream(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> AsyncIterator[TextDelta | StreamFinished]:
        """以流式方式返回同一份离线回复，正文作为一个片段下发。"""
        result = await self.complete(messages, tools)
        if result.message.content:
            yield TextDelta(result.message.content)
        yield StreamFinished(result)

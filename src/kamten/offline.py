from kamten.conversation import Message


class OfflineModel:
    async def respond(self, messages: tuple[Message, ...]) -> str:
        text = messages[-1].text
        if text in {"你好", "嗨", "晚上好"}:
            return "你好，我在。今天想聊点什么？"
        return f"你提到了「{text}」。想先从哪一部分聊起？"

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kamten.application.conversation import Conversation, IncomingMessage
from kamten.channels.qq.onebot import (
    ActionRejected,
    DeliveryUnknown,
    Event,
    Gateway,
    GatewayUnavailable,
    Segment,
    Target,
)
from kamten.models.client import ModelError

LOGGER = logging.getLogger(__name__)
TEXT_LIMIT = 1000
INPUT_LIMIT = 8000
COMMANDS = {"/pause", "/resume", "/status", "/model", "/poke", "/send"}


class QQOutbound:
    def __init__(self, gateway: Gateway, *, file_root: Path | None = None) -> None:
        self._gateway = gateway
        self._file_root = file_root
        self.unconfirmed: deque[tuple[str, str]] = deque(maxlen=128)

    async def _send(self, action: str, params: dict) -> dict:
        try:
            try:
                return await self._gateway.call(action, params)
            except GatewayUnavailable:
                # Safe to retry only when the first attempt wrote no frame.
                await asyncio.sleep(0.2)
                return await self._gateway.call(action, params)
        except DeliveryUnknown as exc:
            self.unconfirmed.append((action, exc.echo))
            LOGGER.warning(
                "QQ delivery unconfirmed action=%s echo=%s", action, exc.echo
            )
            raise

    async def reply(self, event: Event, text: str) -> None:
        action, target = destination(event.target, "send", "_msg")
        for start in range(0, len(text), TEXT_LIMIT):
            segments = []
            if start == 0 and event.message_id is not None:
                segments.append(Segment("reply", {"id": str(event.message_id)}).wire())
            chunk = text[start : start + TEXT_LIMIT]
            segments.append(Segment("text", {"text": chunk}).wire())
            await self._send(action, {**target, "message": segments})

    async def poke(self, target: Target) -> None:
        if target.group_id is None:
            await self._send("friend_poke", {"user_id": target.user_id})
        else:
            await self._send(
                "group_poke", {"group_id": target.group_id, "user_id": target.user_id}
            )

    async def upload(self, target: Target, requested: str) -> None:
        if self._file_root is None or not requested or Path(requested).anchor:
            raise ValueError("文件发送需要启用目录，并使用相对路径")
        try:
            file = (self._file_root / requested).resolve(strict=True)
            if not file.is_relative_to(self._file_root) or not file.is_file():
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            raise ValueError("只允许发送目录内的普通文件") from None
        action, params = destination(target, "upload", "_file")
        await self._send(action, {**params, "file": str(file), "name": file.name})


def destination(target: Target, prefix: str, suffix: str) -> tuple[str, dict]:
    if target.group_id is None:
        return f"{prefix}_private{suffix}", {"user_id": target.user_id}
    return f"{prefix}_group{suffix}", {"group_id": target.group_id}


@dataclass(frozen=True, slots=True)
class QQPolicy:
    bot_id: int
    private_users: frozenset[int]
    groups: frozenset[int]
    admins: frozenset[int]

    def accepts(self, event: Event) -> bool:
        if event.bot_id != self.bot_id:
            return False
        if event.target.group_id is not None:
            return event.target.group_id in self.groups
        return event.target.user_id in (self.private_users | self.admins)

    def is_admin(self, event: Event) -> bool:
        return event.target.group_id is None and event.target.user_id in self.admins


class QQChat:
    def __init__(
        self,
        policy: QQPolicy,
        conversation: Conversation,
        outbound: QQOutbound,
        *,
        switch_model: Callable[[], bool],
    ) -> None:
        self.policy = policy
        self._conversation = conversation
        self._outbound = outbound
        self._switch_model = switch_model
        self._paused = False

    async def handle(self, batch: tuple[Event, ...]) -> None:
        try:
            await self._handle(batch)
        except (GatewayUnavailable, ActionRejected, DeliveryUnknown) as exc:
            LOGGER.warning("QQ action incomplete error=%s", type(exc).__name__)

    async def _handle(self, batch: tuple[Event, ...]) -> None:
        texts = []
        anchor = None
        media = False
        speakers: dict[int, int] = {}
        for event in batch:
            if not self.policy.accepts(event):
                continue
            text = event.text
            command = text.split(maxsplit=1)[0] if text else ""
            if command in COMMANDS:
                if self.policy.is_admin(event):
                    await self._command(event, command, text[len(command) :].strip())
                continue
            if self._paused:
                continue
            is_media = any(part.kind == "image" for part in event.parts)
            if event.kind == "poke":
                text = "戳了戳你"
            if not (text or is_media):
                continue
            if event.directed or event.kind == "poke":
                anchor = event
            media |= is_media
            if text:
                if event.target.group_id is not None:
                    speaker = speakers.setdefault(
                        event.target.user_id, len(speakers) + 1
                    )
                    text = f"成员{speaker}：{text}"
                texts.append(text)

        if anchor is None or self._paused:
            return
        if not texts:
            if media:
                await self._outbound.reply(anchor, "我收到图片了，目前还不能看图。")
            return

        try:
            reply = await self._conversation.reply(
                IncomingMessage(anchor.session, "\n".join(texts)[-INPUT_LIMIT:], "qq")
            )
        except ModelError:
            await self._outbound.reply(anchor, "我这会儿没接上，稍后再聊好吗？")
            return
        if not self._paused:
            await self._outbound.reply(anchor, reply.message.text)

    async def _command(self, event: Event, command: str, argument: str) -> None:
        if command == "/pause":
            self._paused = True
            text = "已暂停聊天。"
        elif command == "/resume":
            self._paused = False
            text = "已恢复聊天。"
        elif command == "/status":
            state = "暂停" if self._paused else "运行"
            text = f"聊天状态：{state}。待核对投递：{len(self._outbound.unconfirmed)}。"
        elif command == "/model":
            text = (
                "已切换首选模型。" if self._switch_model() else "没有可切换的备用模型。"
            )
        elif command == "/poke":
            await self._outbound.poke(event.target)
            return
        else:
            try:
                await self._outbound.upload(event.target, argument)
                text = "文件已发送。"
            except ValueError as exc:
                text = str(exc)
        await self._outbound.reply(event, text)

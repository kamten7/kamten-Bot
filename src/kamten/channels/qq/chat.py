"""根据 QQ 会话权限和接话规则处理聊天、命令及消息发送。"""

import asyncio
import base64
import os
from uuid import uuid4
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
from kamten.media.creation import configured_creator
from kamten.media.jobs import ImageJobs
from kamten.media.images import IMAGE_BUDGET, read_file
from kamten.media.stickers import StickerShelf
from kamten.memory.embedding import configured_embedder
from kamten.persona.energy import Persona
from kamten.channels.qq.followup import FollowUps
from kamten.channels.qq.media import QQMedia

from kamten.tasks.store import TaskStore

LOGGER = logging.getLogger(__name__)
TEXT_LIMIT = 1000
INPUT_LIMIT = 8000
COMMANDS = {"/pause", "/resume", "/status", "/model", "/poke", "/send", "/quiet"}


class QQOutbound:
    """统一执行 QQ 文本、戳一戳和文件发送，并记录待核对结果。"""

    def __init__(self, gateway: Gateway, *, file_root: Path | None = None) -> None:
        """绑定 OneBot 网关和允许发送文件的根目录 file_root。"""
        self._gateway = gateway
        self._file_root = file_root
        self.unconfirmed: deque[tuple[str, str]] = deque(maxlen=128)

    async def _send(self, action: str, params: dict) -> dict:
        """发送一个动作。仅在首次确认未写入请求时尝试一次重发。"""
        try:
            try:
                return await self._gateway.call(action, params)
            except GatewayUnavailable:
                # 首次请求尚未写入连接时才重试，避免在发送结果未知时产生重复消息。
                await asyncio.sleep(0.2)
                return await self._gateway.call(action, params)
        except DeliveryUnknown as exc:
            self.unconfirmed.append((action, exc.echo))
            LOGGER.warning(
                "QQ delivery unconfirmed action=%s echo=%s", action, exc.echo
            )
            raise

    async def reply(self, event: Event, text: str) -> None:
        """将回复按长度拆分，首段引用触发该回复的原消息。"""
        action, target = destination(event.target, "send", "_msg")
        for start in range(0, len(text), TEXT_LIMIT):
            segments = []
            if start == 0 and event.message_id is not None:
                segments.append(Segment("reply", {"id": str(event.message_id)}).wire())
            chunk = text[start : start + TEXT_LIMIT]
            segments.append(Segment("text", {"text": chunk}).wire())
            await self._send(action, {**target, "message": segments})

    async def picture(self, event: Event, data: bytes) -> None:
        """向当前会话发送已经验证的内联图片。"""
        action, params = destination(event.target, "send", "_msg")
        image = Segment(
            "image", {"file": "base64://" + base64.b64encode(data).decode("ascii")}
        )
        await self._send(action, {**params, "message": [image.wire()]})

    async def poke(self, target: Target) -> None:
        """向指定私聊用户或群成员发送戳一戳。"""
        if target.group_id is None:
            await self._send("friend_poke", {"user_id": target.user_id})
        else:
            await self._send(
                "group_poke", {"group_id": target.group_id, "user_id": target.user_id}
            )

    async def upload(self, target: Target, requested: str) -> None:
        """校验相对路径指向允许目录内的普通文件，然后交给网关发送。"""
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
    """根据目标类型生成 OneBot 操作名和用于定位接收者的参数。"""
    if target.group_id is None:
        return f"{prefix}_private{suffix}", {"user_id": target.user_id}
    return f"{prefix}_group{suffix}", {"group_id": target.group_id}


@dataclass(frozen=True, slots=True)
class QQPolicy:
    """定义机器人接收事件和授予管理权限的账号、私聊和群聊范围。"""

    # 允许处理事件的机器人账号。
    bot_id: int
    # 允许发起私聊会话的普通账号集合。
    private_users: frozenset[int]
    # 允许处理消息的群号集合。
    groups: frozenset[int]
    # 允许在私聊执行管理命令的账号集合。
    admins: frozenset[int]

    def accepts(self, event: Event) -> bool:
        """判断事件是否属于配置的机器人及允许的会话。"""
        if event.bot_id != self.bot_id:
            return False
        if event.target.group_id is not None:
            return event.target.group_id in self.groups
        return event.target.user_id in (self.private_users | self.admins)

    def is_admin(self, event: Event) -> bool:
        """仅在管理员本人发起私聊时允许执行管理命令。"""
        return event.target.group_id is None and event.target.user_id in self.admins


class QQChat:
    """连接 QQ 事件、管理员命令与通用会话服务。"""

    def __init__(
        self,
        policy: QQPolicy,
        conversation: Conversation,
        outbound: QQOutbound,
        *,
        switch_model: Callable[[], bool],
        persona: Persona | None = None,
        media: QQMedia | None = None,
        tasks: TaskStore | None = None,
    ) -> None:
        """绑定授权范围、会话服务、消息发送和模型切换函数。"""
        self.policy = policy
        self._conversation = conversation
        self._outbound = outbound
        self._switch_model = switch_model
        self._paused = False
        self._persona = persona
        self._media = media
        self._tasks = tasks
        self._quiet = False
        self.followups = (
            FollowUps(outbound.reply, persona.permits_followup)
            if persona and persona.options.followup_seconds
            else None
        )

    @property
    def paused(self) -> bool:
        """返回当前是否暂停自动回复与补报。"""
        return self._paused

    def observe(self, event: Event) -> None:
        """通知追问计时器有新消息到达，取消同一私聊的旧追问。"""
        if self._media:
            self._media.observe(event)
        if self.followups is not None:
            self.followups.observe(event)

    async def close(self) -> None:
        """关闭所有待发送的追问。"""
        if self.followups is not None:
            await self.followups.close()

    async def handle(self, batch: tuple[Event, ...]) -> None:
        """处理一批 QQ 事件，将网关操作失败记入日志。"""
        try:
            await self._handle(batch)
        except (GatewayUnavailable, ActionRejected, DeliveryUnknown) as exc:
            LOGGER.warning("QQ action incomplete error=%s", type(exc).__name__)

    async def _handle(self, batch: tuple[Event, ...]) -> None:
        """提取批次中的有效上下文，并根据提及、戳一戳和暂停状态决定是否回复。"""
        texts = []
        anchor = None
        candidate = None
        media = False
        speakers: dict[int, int] = {}
        for event in batch:
            if not self.policy.accepts(event):
                continue
            text = event.text
            command = text.split(maxsplit=1)[0] if text else ""
            if self._media and command in {
                "/snapshot",
                "/snapshots",
                "/forward",
                "/sticker",
                "/sticker-vote",
                "/draw",
            }:
                if not self._paused:
                    await self._media_command(
                        event, command, text[len(command) :].strip()
                    )
                continue
            if command == "/task":
                await self._task_command(event, text[len(command) :].strip())
                continue
            if command in COMMANDS:
                if self.policy.is_admin(event):
                    await self._command(event, command, text[len(command) :].strip())
                continue
            if self._paused:
                continue
            is_media = any(part.kind == "image" for part in event.parts)
            if event.kind == "poke":
                text = "戳了戳你"
            rich = self._media and any(
                part.kind in {"forward", "json", "xml", "file"} for part in event.parts
            )
            if not (text or is_media or rich):
                continue
            # 群内聊天可以提供上下文，由明确提及或戳一戳的事件决定是否发送回复。
            if event.directed or event.kind == "poke":
                anchor = event
            media |= is_media
            if text:
                candidate = event
                if event.target.group_id is not None:
                    speaker = speakers.setdefault(
                        event.target.user_id, len(speakers) + 1
                    )
                    text = f"成员{speaker}：{text}"
                texts.append(text)

        proactive = False
        if (
            anchor is None
            and candidate is not None
            and candidate.target.group_id is not None
            and self._persona is not None
            and not self._quiet
            and not self._paused
        ):
            proactive = await self._persona.permits_group(
                candidate.session, candidate.text
            )
            if proactive:
                anchor = candidate
        if anchor is None or self._paused:
            return
        pictures = ()
        if self._media:
            if media:
                # 群内相邻的图片和提问可能来自不同消息，根据授权和顺序收集整批图片。
                collected = {}
                for source in batch:
                    if len(collected) >= IMAGE_BUDGET:
                        break
                    if (
                        source.directed
                        and self.policy.accepts(source)
                        and source.session == anchor.session
                    ):
                        for item in await self._media.pictures(source):
                            collected[item.digest] = item
                            if len(collected) >= IMAGE_BUDGET:
                                break
                pictures = tuple(collected.values())
            rich = await self._media.rich(anchor)
            if rich:
                texts.append(rich)
            attachment = await self._media.attachment(anchor)
            if attachment:
                texts.append(f"已归档附件：{attachment.label}")
        if not texts and not pictures:
            if media:
                await self._outbound.reply(anchor, "我收到图片了，目前还不能看图。")
            return

        joined = "\n".join(texts)[-INPUT_LIMIT:]
        if pictures:
            joined = await self._media.vision.prepare(joined, pictures)
        try:
            reply = await self._conversation.reply(
                IncomingMessage(
                    anchor.session,
                    joined,
                    "qq",
                    images=pictures,
                    proactive=proactive,
                )
            )
        except ModelError:
            await self._outbound.reply(anchor, "我这会儿没接上，稍后再聊好吗？")
            return
        if not self._paused:
            await self._outbound.reply(anchor, reply.message.text)
            if (
                not self._quiet
                and self.followups is not None
                and reply.message.text.rstrip().endswith(("？", "?"))
            ):
                self.followups.schedule(anchor, self._persona.options.followup_seconds)

    async def _task_command(self, event: Event, text: str) -> None:
        """支持当前 QQ 会话的任务提交、查询和取消。"""
        action, _, value = text.partition(" ")
        value = value.strip()
        if self._tasks is None:
            await self._outbound.reply(event, "当前未配置后台任务数据库。")
            return
        if action == "submit" and value and not self._paused:
            try:
                task = await self._tasks.submit(
                    event.session,
                    value,
                    request_key=f"qq-message:{event.message_id}"
                    if event.message_id is not None
                    else None,
                )
                answer = "已入队，任务号：" + task.id
            except ValueError as exc:
                answer = str(exc)
        elif action == "status" and value:
            task = await self._tasks.get(event.session, value)
            answer = "当前会话找不到任务。"
            if task:
                answer = f"{task.id} · {task.state.value}" + (
                    "\n" + task.result[:500] if task.result else ""
                )
        elif action == "cancel" and value:
            answer = (
                "已取消。"
                if await self._tasks.cancel(event.session, value)
                else "没有可取消的任务。"
            )
        elif action == "list":
            items = await self._tasks.recent(event.session)
            answer = (
                "\n".join(f"{item.id} · {item.state.value}" for item in items[:8])
                or "暂无任务。"
            )
        else:
            answer = (
                "/task submit 内容、/task list、/task status 编号、/task cancel 编号"
            )
        await self._outbound.reply(event, answer)

    async def _media_command(self, event: Event, command: str, query: str) -> None:
        """处理合并转发翻页及本群快照的保存和搜索。"""
        if command == "/draw":
            if not self.policy.is_admin(event) or not self._media.archive:
                return
            jobs = ImageJobs(self._media.archive, configured_creator(os.environ))
            try:
                job = await jobs.run(
                    event.session,
                    str(event.message_id)
                    if event.message_id is not None
                    else uuid4().hex,
                    query,
                )
                if job.output:
                    data = await asyncio.to_thread(
                        read_file, job.output, self._media.archive.root
                    )
                    await self._outbound.picture(event, data)
                else:
                    await self._outbound.reply(event, f"图片作业未完成：{job.state}。")
            except ValueError as exc:
                await self._outbound.reply(event, str(exc))
        elif command in {"/sticker", "/sticker-vote"} and self._media.archive:
            shelf = StickerShelf(self._media.archive, configured_embedder(os.environ))
            if command == "/sticker":
                item = await shelf.pick(event.session, query)
                if item:
                    data = await asyncio.to_thread(
                        read_file, item.path, self._media.archive.root
                    )
                    await self._outbound.picture(event, data)
                    await self._outbound.reply(event, f"素材编号 {item.id}")
                else:
                    await self._outbound.reply(event, "没有合适的表情。")
            else:
                key, _, value = query.partition(" ")
                voted = value.strip() in {"1", "-1"} and shelf.vote(
                    event.session, key, int(value)
                )
                await self._outbound.reply(
                    event, "已记录反馈。" if voted else "此项没有可用的反馈机会。"
                )
        elif command == "/forward":
            page = (
                int(query)
                if query.isascii() and query.isdecimal() and len(query) <= 2
                else 1
            )
            await self._outbound.reply(
                event, await self._media.rich(event, page) or "本页没有可读文字。"
            )
        elif event.target.group_id is not None and self._media.archive:
            if command == "/snapshot":
                picture = await self._media.snapshot(event.session)
                if picture:
                    await self._outbound.picture(event, picture)
                else:
                    await self._outbound.reply(event, "暂无可保存的群聊内容。")
            else:
                items = await asyncio.to_thread(
                    self._media.archive.find, event.session, "snapshot", query
                )
                text = "\n".join(f"{item.id[:10]} {item.label[:48]}" for item in items)
                await self._outbound.reply(event, text or "没找到快照。")

    async def _command(self, event: Event, command: str, argument: str) -> None:
        """执行已经通过权限检查的管理员命令，并反馈执行结果。"""
        if command == "/pause":
            self._paused = True
            await self.close()
            text = "已暂停聊天。"
        elif command == "/resume":
            self._paused = False
            text = "已恢复聊天。"
        elif command == "/quiet":
            self._quiet = True
            await self.close()
            text = "已关闭主动接话和延时追问。"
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

"""处理 QQ 图片预取、富文本分页和受限附件归档。"""

import asyncio
from collections import OrderedDict, deque
from dataclasses import replace
from pathlib import Path

from kamten.channels.qq.onebot import (
    ActionRejected,
    DeliveryUnknown,
    Event,
    Gateway,
    GatewayUnavailable,
    read_message_id,
    read_segments,
)
from kamten.media.archive import Archive, Artifact
from kamten.media.images import IMAGE_BUDGET, Picture, PictureCache, read_file
from kamten.media.snapshots import render_snapshot
from kamten.media.vision import Vision

READ_ERRORS = (ValueError, GatewayUnavailable, ActionRejected, DeliveryUnknown)


class QQMedia:
    """只从配置的共享目录接收网关文件，并维护各群的短期快照输入。"""

    def __init__(
        self,
        gateway: Gateway,
        root: Path | None,
        vision: Vision,
        archive: Archive | None,
    ) -> None:
        """绑定网关、共享目录、视觉描述和产物归档。"""
        self.gateway = gateway
        self.root = root
        self.vision = vision
        self.archive = archive
        self.cache = PictureCache()
        self.pending: OrderedDict[tuple, asyncio.Task] = OrderedDict()
        self.recent: OrderedDict[str, deque] = OrderedDict()
        self.capacity = asyncio.Semaphore(4)

    def observe(self, event: Event) -> None:
        """收到有授权的事件后提前读取图片，并保留近期群聊文字。"""
        if (
            self.root
            and event.directed
            and any(part.kind == "image" for part in event.parts)
        ):
            key = (event.session, event.message_id)
            self.pending[key] = asyncio.create_task(self._load_pictures(event))
            if len(self.pending) > 24:
                self.pending.popitem(last=False)[1].cancel()
        if (
            self.archive
            and event.target.group_id
            and event.text
            and not event.text.startswith("/")
        ):
            self.recent.setdefault(event.session, deque(maxlen=20)).append(
                event.text[:300]
            )
            self.recent.move_to_end(event.session)
            if len(self.recent) > 128:
                self.recent.popitem(last=False)

    async def _path(self, action: str, param: str, value: str) -> Path:
        """从网关取得本地导出路径，不读取用户发来的网址。"""
        if not self.root or not 1 <= len(value) <= 1024:
            raise ValueError("未配置共享路径或文件编号无效")
        reply = await self.gateway.call(action, {param: value})
        file = reply.get("file") or reply.get("path")
        if not isinstance(file, str) or not file:
            raise ValueError("网关未给出本地文件")
        return self.root / file

    async def _load_pictures(self, event: Event) -> tuple[Picture, ...]:
        """在并发限制内读取并校验不超过预算的图片。"""
        result = []
        async with self.capacity:
            for part in [p for p in event.parts if p.kind == "image"][:IMAGE_BUDGET]:
                value = part.data.get("file")
                if isinstance(value, str):
                    try:
                        path = await self._path("get_image", "file", value)
                        result.append(await self.cache.load(path, self.root))
                    except READ_ERRORS:
                        continue
        return tuple(result)

    async def pictures(self, event: Event) -> tuple[Picture, ...]:
        """领取预取结果，有需要时再从网关读取。"""
        task = self.pending.pop((event.session, event.message_id), None)
        return await task if task else await self._load_pictures(event)

    async def rich(self, event: Event, page: int = 1) -> str:
        """读取当前会话引用或转发的文字，每页最多五条。"""
        for part in event.parts:
            if part.kind == "reply" and page > 0:
                number = read_message_id(part.data.get("id"))
                if number is None:
                    continue
                try:
                    reply = await self.gateway.call("get_msg", {"message_id": number})
                except READ_ERRORS:
                    continue
                group = event.target.group_id
                if group is not None:
                    allowed = reply.get("message_type") == "group" and str(
                        reply.get("group_id")
                    ) == str(group)
                else:
                    allowed = reply.get("message_type") == "private" and str(
                        reply.get("user_id")
                    ) == str(event.target.user_id)
                if allowed:
                    ref = replace(
                        event,
                        parts=tuple(
                            s
                            for s in read_segments(reply.get("message"))
                            if s.kind != "reply"
                        ),
                    )
                    return await self.rich(ref, page)
            if part.kind in {"json", "xml"}:
                return "收到富文本卡片，未打开外部链接。"
            identifier = part.data.get("id")
            if (
                part.kind == "forward"
                and isinstance(identifier, str)
                and 1 <= len(identifier) <= 256
            ):
                try:
                    payload = await self.gateway.call(
                        "get_forward_msg", {"message_id": identifier}
                    )
                except READ_ERRORS:
                    return "收到合并转发，暂无法读取。"
                messages = payload.get("messages") or payload.get("message")
                if not isinstance(messages, list):
                    return ""
                begin = (max(1, min(page, 10)) - 1) * 5
                output = []
                for row in messages[begin : begin + 5]:
                    if isinstance(row, dict):
                        parts = read_segments(row.get("content", row.get("message")))
                        output.append(
                            "".join(
                                str(p.data.get("text", ""))
                                for p in parts
                                if p.kind == "text"
                            )[:400]
                        )
                return "；".join(filter(None, output))
        return ""

    async def attachment(self, event: Event) -> Artifact | None:
        """读取当前事件的附件并登记引用，拒绝越界或过大的文件。"""
        if self.archive is None or self.root is None:
            return None
        for part in event.parts:
            identifier = part.data.get("file_id") or part.data.get("file")
            if part.kind == "file" and isinstance(identifier, str):
                try:
                    path = await self._path("get_file", "file_id", identifier)
                    data = await asyncio.to_thread(read_file, path, self.root)
                    return await asyncio.to_thread(
                        self.archive.put, event.session, "attachment", path.name, data
                    )
                except READ_ERRORS:
                    return None
        return None

    async def snapshot(self, scope: str) -> bytes | None:
        """仅渲染并保存指定群的近期聊天文字。"""
        lines = tuple(self.recent.get(scope, ()))
        if not lines or not self.archive:
            return None
        picture = await asyncio.to_thread(render_snapshot, lines)
        await asyncio.to_thread(
            self.archive.put, scope, "snapshot", "\n".join(lines), picture
        )
        return picture

    async def close(self) -> None:
        """取消尚未领取的预取任务。"""
        tasks = tuple(self.pending.values())
        self.pending.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

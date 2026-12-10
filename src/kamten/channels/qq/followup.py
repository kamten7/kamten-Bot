"""管理可选的私聊延时追问。"""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from kamten.channels.qq.onebot import (
    ActionRejected,
    DeliveryUnknown,
    Event,
    GatewayUnavailable,
)
from kamten.storage.postgres import StorageError

LOGGER = logging.getLogger(__name__)


class FollowUps:
    """每条私聊输入最多安排一次追问，新输入到达时立即取消旧追问。"""

    def __init__(
        self,
        send: Callable[[Event, str], Awaitable[None]],
        permitted: Callable[[str], Awaitable[bool]],
    ) -> None:
        """绑定发送回调和计时结束时的权限检查。"""
        self._send = send
        self._permitted = permitted
        self._latest: OrderedDict[str, Event] = OrderedDict()
        self._tasks: dict[str, asyncio.Task] = {}

    def observe(self, event: Event) -> None:
        """记录最新私聊输入，并释放该会话先前的追问。"""
        if event.target.group_id is not None:
            return
        task = self._tasks.pop(event.session, None)
        if task is not None:
            task.cancel()
        self._latest[event.session] = event
        self._latest.move_to_end(event.session)
        if len(self._latest) > 256:
            scope, _ = self._latest.popitem(last=False)
            expired = self._tasks.pop(scope, None)
            if expired is not None:
                expired.cancel()

    def schedule(self, event: Event, seconds: float) -> None:
        """只为当前仍是最新输入的普通私聊消息设置一次计时。"""
        scope = event.session
        if (
            event.message_id is None
            or self._latest.get(scope) is not event
            or scope in self._tasks
        ):
            return
        self._tasks[scope] = asyncio.create_task(self._later(event, seconds))

    async def _later(self, event: Event, seconds: float) -> None:
        """在等待结束后再次判断输入是否仍有效，以及角色是否允许追问。"""
        scope = event.session
        try:
            await asyncio.sleep(seconds)
            if self._latest.get(scope) is event and await self._permitted(scope):
                self._latest.pop(scope, None)
                await self._send(event, "刚才的话题，想继续聊的话我在。")
        except (
            ActionRejected,
            DeliveryUnknown,
            GatewayUnavailable,
            StorageError,
        ) as exc:
            LOGGER.info("追问未完成，错误类型为 %s", type(exc).__name__)
        except Exception as exc:
            LOGGER.warning("追问暂不可用，错误类型为 %s", type(exc).__name__)
        finally:
            if self._tasks.get(scope) is asyncio.current_task():
                del self._tasks[scope]

    async def close(self) -> None:
        """取消全部待追问任务并清除待确认输入。"""
        tasks = tuple(self._tasks.values())
        self._tasks.clear()
        self._latest.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

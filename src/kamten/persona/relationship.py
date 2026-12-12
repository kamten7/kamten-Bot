"""按互动积累判断关系阶段，供角色提示词调整距离和主动程度。

阶段只由已保存的记忆条数和认识天数决定，不额外建表：记忆按主体保存，条数
大体反映聊过多少轮，最早一条的时间就是认识的起点。

- new：记忆不足三条，还是刚认识；
- close：记忆至少十条且认识满一周；
- familiar：介于两者之间。
"""

from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from kamten.persona.clock import local_now

# 判断阶段的两个门槛。
NEW_LIMIT = 3
CLOSE_COUNT = 10
CLOSE_DAYS = 7


def stage_for(count: int, first_at: datetime | None, now: datetime) -> str:
    """返回关系阶段标识。

    count 是主体已有的记忆条数，first_at 是最早一条记忆的时间，now 是当前时刻。
    没有记忆时返回 new。
    """
    if first_at is None or count < NEW_LIMIT:
        return "new"
    days = max(0, (now - first_at).days)
    if count >= CLOSE_COUNT and days >= CLOSE_DAYS:
        return "close"
    return "familiar"


class Relationship(Protocol):
    """约定如何读取一名主体当前的关系阶段。"""

    async def stage(self, subject: str) -> str:
        """返回 new、familiar 或 close。"""
        ...


class NewRelationship:
    """离线模式使用：始终按刚认识处理。"""

    async def stage(self, subject: str) -> str:
        """不读取存储，直接返回 new。"""
        return "new"


class JournalRelationship:
    """用记忆条数和最早记忆时间判断关系阶段。"""

    def __init__(self, journal, *, now: Callable[[], datetime] = local_now) -> None:
        """绑定记忆仓库和可替换的时钟。"""
        self._journal = journal
        self._now = now

    async def stage(self, subject: str) -> str:
        """读取该主体的记忆概况并换算成阶段。"""
        count, first_at = await self._journal.acquaintance(subject)
        return stage_for(count, first_at, self._now())

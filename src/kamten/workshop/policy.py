"""定义后台工坊的准入规则、 UTC 时间窗和会话选项。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class Trigger(StrEnum):
    """明确区分一次工坊运行的来源。"""

    MANUAL = "manual"
    SCHEDULE = "schedule"
    EVENT = "event"


class Policy(StrEnum):
    """收到前台新消息时，活动工坊可以采用的策略。"""

    PAUSE = "pause"
    BUFFER = "buffer"
    CONTINUE = "continue"


class AdmissionDenied(ValueError):
    """当前时刻或会话状态不允许开启一轮工坊。"""


@dataclass(frozen=True, slots=True)
class Settings:
    """由用户在单个会话中明确设置的工坊权限。"""

    # 是否允许工坊接收任何新运行，默认关闭。
    enabled: bool = False
    # 暂停接收新运行和恢复已暂停的工作。
    paused: bool = False
    # 是否在每日窗口内启动一轮。
    scheduled: bool = False
    # 是否允许受信事件触发一轮。
    events: bool = False
    # 活动工坊收取前台消息时的行为。
    policy: Policy = Policy.CONTINUE
    # 按 UTC 小时指定目标时段；首尾相同表示全天。
    start_hour: int = 0
    end_hour: int = 0
    # 两次工坊开始时间需间隔的秒数。
    cooldown: int = 30
    # 每 UTC 日允许接收的最大次数。
    daily_limit: int = 5
    # 自动触发时使用的工作说明。
    prompt: str = "整理当前事件或工作目标，给出一份简短的核对报告。"
    # 大于零时启用离线演示，单位为秒。
    demo_seconds: int = 5

    def __post_init__(self) -> None:
        """校验时段、配额、任务说明和联调时间上限。"""
        if not (0 <= self.start_hour < 24 and 0 <= self.end_hour < 24):
            raise ValueError("时段须为 0 至 23 的 UTC 小时")
        if not (0 <= self.cooldown <= 3600 and 1 <= self.daily_limit <= 20):
            raise ValueError("冷却须为 0 至 3600 秒，每日配额须为 1 至 20")
        if (
            not 1 <= len(self.prompt.strip()) <= 2000
            or not 0 <= self.demo_seconds <= 20
        ):
            raise ValueError("工作说明须为 1 至 2000 字，演示须为 0 至 20 秒")

    def allowed_at(self, now: datetime) -> bool:
        """处理连续时段、跨午夜时段和全天三种情况。"""
        start, end = self.start_hour, self.end_hour
        if start == end:
            return True
        if start < end:
            return start <= now.hour < end
        return now.hour >= start or now.hour < end

    def schedule_key(self, now: datetime) -> str:
        """为同一个调度窗口生成稳定编号，跨午夜仍属于同一窗口。"""
        day = now.date()
        if self.start_hour > self.end_hour and now.hour < self.end_hour:
            day -= timedelta(days=1)
        return f"day:{day.isoformat()}"

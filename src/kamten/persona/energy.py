"""按主体记录精力，以本地作息与冷却控制会话主动性。"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import asyncpg

from kamten.persona.clock import local_now
from kamten.persona.prompt import (
    DEFAULT_STYLE,
    STYLES,
    build_persona_prompt,
    style_keys,
)
from kamten.persona.relationship import NewRelationship, Relationship

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PersonaOptions:
    """控制角色名称、表达风格及未经直接请求时的参与方式。"""

    # 用于会话表达的角色名称。
    name: str = "Kamten"
    # 是否允许参与白名单群内面向大家的提问。
    proactive: bool = False
    # 私聊提问未获回应时的等待秒数。零表示禁止追问。
    followup_seconds: float = 0
    # 表达风格标识，取值为 prompt.STYLES 中的一项。
    style: str = DEFAULT_STYLE


def load_persona(env: Mapping[str, str]) -> PersonaOptions:
    """读取角色配置。自动接话和追问默认关闭，风格默认顾问式。"""
    name = env.get("KAMTEN_PERSONA_NAME", "Kamten").strip()
    value = env.get("KAMTEN_PROACTIVE", "0").strip()
    wait = env.get("KAMTEN_FOLLOWUP_SECONDS", "0").strip()
    style = env.get("KAMTEN_PERSONA_STYLE", DEFAULT_STYLE).strip().lower()
    if not name or len(name) > 30 or not name.isprintable():
        raise ValueError("KAMTEN_PERSONA_NAME 必须是 1 至 30 个可见字符")
    if value not in {"0", "1"}:
        raise ValueError("KAMTEN_PROACTIVE 必须是 0 或 1")
    if not wait.isascii() or not wait.isdecimal() or len(wait) > 4 or int(wait) > 3600:
        raise ValueError("KAMTEN_FOLLOWUP_SECONDS 必须是 0 至 3600 的整数")
    if style not in STYLES:
        raise ValueError(f"KAMTEN_PERSONA_STYLE 必须是 {style_keys()}")
    return PersonaOptions(name, value == "1", int(wait), style)


@dataclass(frozen=True, slots=True)
class EnergyState:
    """保存一个会话的精力及主动接话时刻。"""

    # 当前剩余精力比例，取值为零至一。
    charge: float
    # 最近一次写入精力的时刻，带时区信息。
    updated_at: datetime
    # 上一次主动接话的时间。尚未主动参与时为空。
    last_proactive_at: datetime | None = None


class EnergyStore(Protocol):
    """约定不同后端如何读取与保存主体精力。"""

    async def read(self, subject: str) -> EnergyState | None:
        """读取已有精力。首次对话时返回空值。"""
        ...

    async def save(self, subject: str, state: EnergyState) -> None:
        """保存指定主体的精力快照。"""
        ...


class MemoryEnergyStore:
    """为离线模式提供进程内精力存储。"""

    def __init__(self) -> None:
        """创建按主体保存精力的字典。"""
        self._states: dict[str, EnergyState] = {}

    async def read(self, subject: str) -> EnergyState | None:
        """返回指定主体的精力快照。"""
        return self._states.get(subject)

    async def save(self, subject: str, state: EnergyState) -> None:
        """替换指定主体的精力快照。"""
        self._states[subject] = state


class PostgresEnergyStore:
    """把精力与冷却时刻保留到 PostgreSQL，供重启后恢复。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """绑定 PostgreSQL 连接池。"""
        self._pool = pool

    async def read(self, subject: str) -> EnergyState | None:
        """读取一个主体的最近精力值和主动接话时刻。"""
        row = await self._pool.fetchrow(
            "SELECT charge, updated_at, last_proactive_at FROM kamten_energy WHERE subject=$1",
            subject,
        )
        return EnergyState(*row.values()) if row is not None else None

    async def save(self, subject: str, state: EnergyState) -> None:
        """保存快照。较早的写入不得覆盖较新的精力状态。"""
        await self._pool.execute(
            """
            INSERT INTO kamten_energy (subject, charge, updated_at, last_proactive_at)
            VALUES ($1,$2,$3,$4)
            ON CONFLICT (subject) DO UPDATE SET charge=EXCLUDED.charge, updated_at=EXCLUDED.updated_at,
                last_proactive_at=EXCLUDED.last_proactive_at
            WHERE kamten_energy.updated_at <= EXCLUDED.updated_at
            """,
            subject,
            state.charge,
            state.updated_at,
            state.last_proactive_at,
        )


class Persona:
    """根据作息、交互消耗与恢复速度计算接话和表达策略。"""

    def __init__(
        self,
        options: PersonaOptions,
        store: EnergyStore,
        *,
        relationship: Relationship | None = None,
        now: Callable[[], datetime] = local_now,
    ) -> None:
        """绑定角色设置、精力存储、关系阶段来源和可替换时钟。"""
        self.options = options
        self._store = store
        self._relationship = relationship or NewRelationship()
        self._now = now

    def _resting(self, now: datetime) -> bool:
        """本地时间 23 时至次日 8 时进入静默时段。"""
        return not 8 <= now.hour < 23

    async def _state(self, subject: str, now: datetime) -> EnergyState:
        """按距上次交互的时间恢复精力，看护时钟倒退的情况。"""
        stored = await self._store.read(subject)
        current = now.astimezone(UTC)
        if stored is None:
            return EnergyState(0.8, current)
        hours = max(0.0, (current - stored.updated_at).total_seconds()) / 3600
        return EnergyState(
            min(1.0, stored.charge + hours * 0.22), current, stored.last_proactive_at
        )

    async def status(self, subject: str) -> dict:
        """为浏览器返回当前精力百分比和简单状态。"""
        now = self._now()
        level = (await self._state(subject, now)).charge
        label = (
            "休息时段" if self._resting(now) else ("偏低" if level < 0.45 else "平稳")
        )
        return {"label": label, "percent": round(level * 100)}

    async def hint(self, subject: str) -> str:
        """返回本轮完整的角色提示词，低精力或静默时只压缩篇幅。

        身份、职责、边界和语气集中在 persona.prompt 中生成，关系阶段由
        relationship 按记忆积累给出，这里只负责合并表达预算，避免人格描述散落
        在多处后互相不一致。
        """
        now = self._now()
        state = await self._state(subject, now)
        compact = self._resting(now) or state.charge < 0.45
        stage = await self._relationship.stage(subject)
        return build_persona_prompt(
            self.options.name, self.options.style, compact=compact, stage=stage
        )

    async def replied(self, subject: str, proactive: bool) -> None:
        """记录生成回复的精力消耗，主动参与比直接回复消耗更多。"""
        try:
            now = self._now()
            state = await self._state(subject, now)
            energy = max(0.0, state.charge - (0.22 if proactive else 0.09))
            await self._store.save(
                subject,
                EnergyState(
                    energy,
                    state.updated_at,
                    state.updated_at if proactive else state.last_proactive_at,
                ),
            )
        except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
            LOGGER.warning("精力保存暂不可用，错误类型为 %s", type(exc).__name__)

    async def permits_group(self, subject: str, text: str) -> bool:
        """仅在非静默、精力充足且冷却结束后参与群内公开提问。"""
        now = self._now()
        if not self.options.proactive or self._resting(now):
            return False
        if not text.rstrip().endswith(("?", "？")) or not any(
            word in text for word in ("大家", "你们", "有谁")
        ):
            return False
        state = await self._state(subject, now)
        return state.charge >= 0.6 and (
            state.last_proactive_at is None
            or state.updated_at - state.last_proactive_at >= timedelta(minutes=15)
        )

    async def permits_followup(self, subject: str) -> bool:
        """仅在启用追问、非静默且精力足够时允许一次提醒。"""
        now = self._now()
        if self.options.followup_seconds <= 0 or self._resting(now):
            return False
        return (await self._state(subject, now)).charge >= 0.55

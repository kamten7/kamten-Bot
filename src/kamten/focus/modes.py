"""维护 Web 会话的聚焦模式和授权有效期。"""

from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from uuid import uuid4


class Mode(StrEnum):
    """可由用户从工作台显式选择的模式。"""

    # 组织创作项目和角色素材。
    CREATIVE = "creative"
    # 操作自建网页演示。
    BROWSER = "browser"
    # 操作指定的 Android 演示。
    ANDROID = "android"
    # 预览用户选择的相机或视频帧。
    CAMERA = "camera"


COMMON_TOOLS = frozenset({"focus_status", "focus_context"})
MODE_TOOLS = {
    Mode.CREATIVE: COMMON_TOOLS | {"focus_project"},
    Mode.BROWSER: COMMON_TOOLS | {"focus_controls"},
    Mode.ANDROID: COMMON_TOOLS | {"focus_controls"},
    Mode.CAMERA: COMMON_TOOLS | {"focus_frames"},
}


class FocusDenied(ValueError):
    """当前会话的聚焦授权已失效或与动作不符。"""


@dataclass(slots=True)
class FocusRun:
    """一个会话当前持有的聚焦授权和临时上下文。"""

    # 该次授权选中的模式。
    mode: Mode
    # 每次进入重新生成的授权编号。
    token: str
    # 单调时钟上的空闲到期时间。
    deadline: float
    # 当前适配器独占的临时状态，退出时清空。
    data: dict = field(default_factory=dict, repr=False)
    # 可展示给用户的有界操作摘要。
    notes: list[str] = field(default_factory=list)

    def record(self, note: str) -> None:
        """只保留最近八条短摘要。"""
        self.notes.append(note[:240])
        del self.notes[:-8]


class Focus:
    """按会话管理模式切换、超时和已有工具请求的撤销。"""

    def __init__(
        self, idle_seconds: int = 120, *, clock: Callable[[], float] = monotonic
    ):
        """使用单调时钟，允许测试注入时钟并限制空闲时间。"""
        if not 1 <= idle_seconds <= 3600:
            raise ValueError("聚焦空闲时间须为 1 至 3600 秒")
        self.idle_seconds = idle_seconds
        self._clock = clock
        self._runs: dict[str, FocusRun] = {}
        self._previous: OrderedDict[str, dict] = OrderedDict()
        self._turn: ContextVar[tuple[str, str] | None] = ContextVar(
            "focus_turn", default=None
        )

    def sweep(self) -> None:
        """清理已经到达空闲期限的模式。"""
        now = self._clock()
        for scope, run in tuple(self._runs.items()):
            if now >= run.deadline:
                self._finish(scope, "timeout")

    def _finish(self, scope: str, reason: str) -> None:
        """保留有界摘要并释放该次模式的临时状态。"""
        run = self._runs.pop(scope)
        self._previous[scope] = {
            "mode": run.mode.value,
            "reason": reason,
            "summary": tuple(run.notes),
        }
        self._previous.move_to_end(scope)
        if len(self._previous) > 128:
            self._previous.popitem(last=False)
        run.data.clear()

    def snapshot(self, scope: str) -> dict:
        """返回当前工具范围及最近一次退出的原因和摘要。"""
        self.sweep()
        run = self._runs.get(scope)
        return {
            "mode": run.mode.value if run else None,
            "token": run.token if run else None,
            "tools": sorted(MODE_TOOLS[run.mode]) if run else [],
            "idle_seconds": self.idle_seconds,
            "expires_in": max(0, round(run.deadline - self._clock(), 1))
            if run
            else None,
            "summary": tuple(run.notes) if run else (),
            "previous": self._previous.get(scope),
        }

    def enter(self, scope: str, mode: Mode) -> dict:
        """显式进入模式，替换之前的授权并保留退出摘要。"""
        self.sweep()
        if scope in self._runs:
            self._finish(scope, "switched")
        elif len(self._runs) >= 128:
            raise FocusDenied("聚焦会话已满")
        self._runs[scope] = FocusRun(
            mode, uuid4().hex, self._clock() + self.idle_seconds
        )
        return self.snapshot(scope)

    def require(
        self, scope: str, token: str, mode: Mode | None = None, *, touch: bool = True
    ) -> FocusRun:
        """检查当前授权编号和模式，通过后按需续期。"""
        self.sweep()
        run = self._runs.get(scope)
        if run is None or run.token != token or (mode is not None and run.mode != mode):
            raise FocusDenied("聚焦授权已失效，请重新进入模式")
        if touch:
            run.deadline = self._clock() + self.idle_seconds
        return run

    def exit(self, scope: str, token: str) -> dict:
        """退出匹配的模式，使此前签发的工具请求失效。"""
        self.require(scope, token, touch=False)
        self._finish(scope, "exited")
        return self.snapshot(scope)

    @contextmanager
    def turn(self, scope: str) -> Iterator[None]:
        """在一轮模型请求开始时绑定当前授权，避免切换后沿用旧请求。"""
        self.sweep()
        run = self._runs.get(scope)
        marker = self._turn.set((scope, run.token) if run else None)
        try:
            yield
        finally:
            self._turn.reset(marker)

    def current(self) -> FocusRun | None:
        """验证模型轮次所持有的授权仍然有效。"""
        context = self._turn.get()
        if context is None:
            return None
        try:
            return self.require(*context, touch=False)
        except FocusDenied:
            return None

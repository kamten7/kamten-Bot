"""有限的演示控件、动作复核和可回放宏。"""

from dataclasses import dataclass
from enum import StrEnum
from io import BytesIO

from PIL import Image, ImageDraw


class Step(StrEnum):
    """演示适配器允许执行的固定动作。"""

    # 定位并标记演示条目。
    SELECT = "select"
    # 确认已经标记的条目。
    CONFIRM = "confirm"
    # 将演示恢复到初始状态。
    RESET = "reset"


@dataclass(frozen=True, slots=True)
class Transition:
    """宏中保存的已复核操作。"""

    # 执行的固定动作。
    action: Step
    # 动作开始时实际观察到的状态。
    before: str
    # 动作结束后实际观察到的状态。
    after: str

    def payload(self) -> dict:
        """生成可保存和回放的结构化记录。"""
        return {"action": self.action.value, "before": self.before, "after": self.after}


LABELS = {Step.SELECT: "标记条目", Step.CONFIRM: "确认标记", Step.RESET: "复位"}
EDGES = {("ready", Step.SELECT): "selected", ("selected", Step.CONFIRM): "done"}


def advance(state: str, action: Step) -> str:
    """根据固定规则计算下一状态，拒绝越过确认步骤。"""
    if action is Step.RESET:
        return "ready"
    target = EDGES.get((state, action))
    if target is None:
        raise ValueError("动作与当前控件状态不匹配")
    return target


class Demo:
    """在自建演示中执行可复核动作，验证宏后再应用结果。"""

    def __init__(self) -> None:
        """准备空白条目和有界的动作记录。"""
        self.state = "ready"
        self.steps: list[Transition] = []

    def view(self) -> dict:
        """返回控件树、启用状态和近期宏步骤。"""
        return {
            "state": self.state,
            "controls": [
                {
                    "id": action.value,
                    "role": "button",
                    "label": label,
                    "enabled": action is Step.RESET or (self.state, action) in EDGES,
                }
                for action, label in LABELS.items()
            ],
            "steps": [step.payload() for step in self.steps],
        }

    def perform(self, action: Step) -> None:
        """执行一个已定位的动作并记录前后状态。"""
        before = self.state
        self.state = advance(before, action)
        self.steps = (self.steps + [Transition(action, before, self.state)])[-12:]

    def replay(self, macro: list[Transition]) -> None:
        """先在影子状态验证整组动作，任一步不符时保留原状态。"""
        candidate = self.state
        for step in macro:
            if (
                step.before != candidate
                or advance(candidate, step.action) != step.after
            ):
                raise ValueError("宏的前置或复核状态不匹配")
            candidate = step.after
        self.state = candidate
        self.steps = (self.steps + macro)[-12:]

    def screenshot(self) -> bytes:
        """把当前演示状态渲染成可检查的 PNG 快照。"""
        canvas = Image.new("RGB", (480, 180), "#f5f4ec")
        painter = ImageDraw.Draw(canvas)
        painter.rectangle((15, 15, 465, 165), outline="#5e7247", width=2)
        painter.text((36, 40), "Kamten browser demo", fill="#183431", font_size=24)
        painter.text(
            (36, 88), f"Observed state: {self.state}", fill="#183431", font_size=18
        )
        output = BytesIO()
        canvas.save(output, "PNG")
        return output.getvalue()

"""验证聚焦模式的会话隔离、换代和空闲过期。"""

import unittest

from kamten.focus.modes import Focus, FocusDenied, Mode


class FocusModeTests(unittest.TestCase):
    """通过注入时钟复现聚焦状态转换。"""

    def test_switch_releases_old_ticket(self):
        """模式切换和重新进入都撤销先前模型轮次的授权。"""
        focus = Focus()
        first = focus.enter("one", Mode.CREATIVE)["token"]
        with focus.turn("one"):
            run = focus.require("one", first)
            run.record("项目已选择")
            run.data["temporary"] = object()
            current = focus.enter("one", Mode.CREATIVE)
            self.assertIsNone(focus.current())
            self.assertFalse(run.data)
            self.assertEqual(current["previous"]["summary"], ("项目已选择",))
        with self.assertRaises(FocusDenied):
            focus.require("two", current["token"])
        with self.assertRaises(FocusDenied):
            focus.exit("one", first)
        self.assertEqual(
            focus.exit("one", current["token"])["previous"]["reason"], "exited"
        )

    def test_idle_deadline(self):
        """读取状态不续期，主动操作续期，超时回收临时上下文。"""
        now = [0.0]
        focus = Focus(5, clock=lambda: now[0])
        token = focus.enter("one", Mode.CAMERA)["token"]
        now[0] = 4
        focus.require("one", token).record("已读入双帧")
        now[0] = 8
        self.assertEqual(focus.snapshot("one")["mode"], "camera")
        now[0] = 9
        focus.sweep()
        self.assertEqual(focus.snapshot("one")["previous"]["reason"], "timeout")
        with self.assertRaises(FocusDenied):
            focus.require("one", token)

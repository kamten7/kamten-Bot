"""验证自建演示的控件状态、快照和宏回放。"""

import unittest

from kamten.focus.demo import Demo, Step, Transition


class DemoTests(unittest.TestCase):
    """覆盖有限动作的执行和宏失败回退。"""

    def test_replay_validates_all_steps_before_mutating_state(self):
        """宏与真实前置状态不符时保留原状态和记录。"""
        demo = Demo()
        with self.assertRaises(ValueError):
            demo.perform(Step.CONFIRM)
        self.assertEqual(demo.state, "ready")
        demo.perform(Step.SELECT)
        demo.perform(Step.CONFIRM)
        saved = demo.steps[:]
        self.assertEqual(demo.view()["state"], "done")
        self.assertTrue(demo.screenshot().startswith(b"\x89PNG"))
        demo.perform(Step.RESET)
        invalid = saved[:1] + [Transition(Step.CONFIRM, "selected", "ready")]
        before = demo.view()
        with self.assertRaises(ValueError):
            demo.replay(invalid)
        self.assertEqual(demo.view(), before)
        demo.replay(saved)
        self.assertEqual(demo.state, "done")

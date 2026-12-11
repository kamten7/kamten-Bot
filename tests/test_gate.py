"""验证发布门对非零退出、超时、收集错误和探针状态的处理。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

from kamten.release.gate import ProbeResult, ReleaseGate, Step


class GateTests(unittest.TestCase):
    """用短命令覆盖验证门的各类失败路径。"""

    def setUp(self):
        """为每个测试准备独立项目和制品目录。"""
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.project = Path(self.directory.name)
        self.artifacts = self.project / "artifacts"

    def gate(self, steps, probe=None) -> ReleaseGate:
        """组装使用临时目录的验证门。"""
        return ReleaseGate(
            self.project,
            artifacts=self.artifacts,
            steps=steps,
            probe=probe or (lambda _project: ProbeResult(True, "HTTP 200", None, 1)),
        )

    def test_passing_gate_writes_artifacts_and_summary(self):
        """确认全部步骤成功时通过，并保留每步输出和摘要。"""
        report = self.gate(
            [
                Step("ok", (sys.executable, "-c", "print('ok')"), 10),
                Step("probe", None, 10, probe=True),
            ]
        ).run()
        self.assertTrue(report.passed)
        self.assertIsNone(report.reason)
        summary = json.loads((self.artifacts / "summary.json").read_text("utf-8"))
        self.assertTrue(summary["passed"])
        self.assertEqual([step["name"] for step in summary["steps"]], ["ok", "probe"])
        artifact = Path(summary["steps"][0]["artifact"])
        self.assertTrue(artifact.is_file())
        self.assertIn("--- stdout ---", artifact.read_text(encoding="utf-8"))
        self.assertEqual(len(summary["steps"][0]["stdout_sha256"]), 64)

    def test_non_zero_exit_is_rejected(self):
        """确认非零退出码被拒绝，并记录真实退出码。"""
        report = self.gate(
            [
                Step(
                    "tests",
                    (sys.executable, "-c", "raise SystemExit(3)"),
                    10,
                ),
                Step("probe", None, 10, probe=True),
            ]
        ).run()
        self.assertFalse(report.passed)
        self.assertEqual(report.reason, "step_failed")
        self.assertEqual(report.steps[0].exit_code, 3)
        artifact = Path(report.steps[0].artifact).read_text(encoding="utf-8")
        self.assertIn("exit_code: 3", artifact)

    def test_timeout_is_rejected(self):
        """确认超时被记录为失败，而不是当作通过。"""
        report = self.gate(
            [
                Step(
                    "slow",
                    (sys.executable, "-c", "import time; time.sleep(3)"),
                    0.3,
                ),
                Step("probe", None, 10, probe=True),
            ]
        ).run()
        self.assertFalse(report.passed)
        self.assertEqual(report.reason, "timeout")
        self.assertTrue(report.steps[0].timed_out)
        self.assertIsNone(report.steps[0].exit_code)

    def test_empty_test_run_is_rejected(self):
        """确认收集不到用例时即使退出码为零也拒绝通过。"""
        report = self.gate(
            [
                Step("tests", (sys.executable, "-c", "print('Ran 0 tests')"), 10),
                Step("probe", None, 10, probe=True),
            ]
        ).run()
        self.assertFalse(report.passed)
        self.assertEqual(report.reason, "test_collection")
        self.assertFalse(report.steps[0].passed)

    def test_disabled_and_missing_probe_are_rejected(self):
        """确认禁用探针或没有配置探针都不能通过。"""
        disabled = self.gate([Step("probe", None, 10, probe=True)]).run(probe=False)
        self.assertFalse(disabled.passed)
        self.assertEqual(disabled.reason, "probe_disabled")
        missing = self.gate(
            [Step("ok", (sys.executable, "-c", "print('ok')"), 10)]
        ).run()
        self.assertFalse(missing.passed)
        self.assertEqual(missing.reason, "probe_missing")

    def test_config_and_probe_errors_are_rejected(self):
        """确认缺少工具、干启动配置错误和探针失败都被记录。"""
        missing_tool = self.gate(
            [
                Step("style", ("no-such-tool-kamten",), 5),
                Step("probe", None, 5, probe=True),
            ]
        ).run()
        self.assertEqual(missing_tool.reason, "config_error")
        bad_config = self.gate(
            [
                Step("dry-start", (sys.executable, "-c", "raise SystemExit(2)"), 5),
                Step("probe", None, 5, probe=True),
            ]
        ).run()
        self.assertEqual(bad_config.reason, "config_error")
        broken_probe = self.gate(
            [Step("probe", None, 5, probe=True)],
            probe=lambda _project: ProbeResult(False, "连接被拒绝"),
        ).run()
        self.assertEqual(broken_probe.reason, "probe_failed")
        self.assertIn("连接被拒绝", broken_probe.steps[0].detail)

    def test_probe_exception_is_captured(self):
        """确认探针自身抛错时仍保留制品并拒绝通过。"""

        def explode(_project):
            """模拟探针实现异常。"""
            raise RuntimeError("probe boom")

        report = self.gate([Step("probe", None, 5, probe=True)], probe=explode).run()
        self.assertFalse(report.passed)
        self.assertEqual(report.reason, "probe_error")
        self.assertTrue(Path(report.steps[0].artifact).is_file())

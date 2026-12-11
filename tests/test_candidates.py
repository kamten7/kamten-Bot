"""验证候选补丁的范围校验、批准、隔离验证和回滚审计。"""

import json
import tempfile
import unittest
from pathlib import Path

from kamten.release.candidates import CandidateError, CandidateWorkspace
from kamten.release.demo import (
    ALLOWED,
    FAILING_PATCH,
    NORMAL_PATCH,
    SAMPLE_FILES,
    run_demo,
)


def project(root: Path) -> Path:
    """在测试临时目录写入演示项目。"""
    root.mkdir()
    for name, content in SAMPLE_FILES.items():
        (root / name).write_text(content, encoding="utf-8")
    return root


class CandidateTests(unittest.TestCase):
    """覆盖候选变更的正常和拒绝路径。"""

    def test_manifest_approval_verify_and_rollback(self):
        """确认未批准不能验证，批准后按哈希记录并恢复基线。"""
        with tempfile.TemporaryDirectory() as directory:
            source = project(Path(directory) / "project")
            workspace = CandidateWorkspace.create(source, NORMAL_PATCH, allowed=ALLOWED)
            try:
                self.assertEqual(len(workspace.manifest.changes), 1)
                change = workspace.manifest.changes[0]
                self.assertEqual(change.path, "calc.py")
                self.assertEqual(change.kind, "modified")
                self.assertRegex(workspace.manifest.digest, r"^[0-9a-f]{64}$")
                with self.assertRaises(CandidateError):
                    workspace.verify()
                with self.assertRaises(CandidateError):
                    workspace.approve("0" * 64)
                workspace.approve(workspace.manifest.digest)
                self.assertTrue(workspace.verify(timeout=30))
                self.assertIn(
                    "return a + b",
                    (workspace.candidate / "calc.py").read_text(encoding="utf-8"),
                )
                self.assertTrue(workspace.rollback())
                self.assertIn(
                    "return a - b",
                    (workspace.candidate / "calc.py").read_text(encoding="utf-8"),
                )
                audit = json.loads(workspace.audit_path.read_text(encoding="utf-8"))
                steps = [item["step"] for item in audit["steps"]]
                for step in ("manifest", "approve", "verify", "rollback"):
                    self.assertIn(step, steps)
                self.assertEqual(audit["approval"], workspace.manifest.digest)
                self.assertTrue(audit["rolled_back"])
            finally:
                workspace.cleanup()

    def test_failing_candidate_is_rejected_and_rolled_back(self):
        """确认失败候选不会通过验证，回滚后哈希恢复。"""
        with tempfile.TemporaryDirectory() as directory:
            source = project(Path(directory) / "project")
            workspace = CandidateWorkspace.create(
                source, FAILING_PATCH, allowed=ALLOWED
            )
            try:
                workspace.approve(workspace.manifest.digest)
                self.assertFalse(workspace.verify(timeout=30))
                self.assertNotEqual(workspace.verification["exit_code"], 0)
                self.assertTrue(workspace.rollback())
                self.assertIn(
                    "return a - b",
                    (workspace.candidate / "calc.py").read_text(encoding="utf-8"),
                )
                audit = json.loads(workspace.audit_path.read_text(encoding="utf-8"))
                verify = next(
                    item for item in audit["steps"] if item["step"] == "verify"
                )
                self.assertFalse(verify["detail"]["passed"])
            finally:
                workspace.cleanup()

    def test_path_scope_and_context_are_checked(self):
        """确认越界路径、未授权文件和错误上下文都会被拒绝。"""
        with tempfile.TemporaryDirectory() as directory:
            source = project(Path(directory) / "project")
            traversal = """--- a/../outside.txt
+++ b/../outside.txt
@@ -1 +1 @@
-old
+new
"""
            with self.assertRaises(CandidateError):
                CandidateWorkspace.create(source, traversal, allowed=ALLOWED)
            unauthorized = """--- a/test_calc.py
+++ b/test_calc.py
@@ -1 +1 @@
-\"\"\"验证演示项目的加法。\"\"\"
+\"\"\"改动测试文件。\"\"\"
"""
            with self.assertRaises(CandidateError):
                CandidateWorkspace.create(source, unauthorized, allowed=("calc.py",))
            tampered = NORMAL_PATCH.replace("-    return a - b", "-    return a - c")
            with self.assertRaises(CandidateError):
                CandidateWorkspace.create(source, tampered, allowed=ALLOWED)

    def test_added_file_keeps_manifest_hash(self):
        """确认新增文件也能进入清单并在回滚后删除。"""
        with tempfile.TemporaryDirectory() as directory:
            source = project(Path(directory) / "project")
            patch = """--- /dev/null
+++ b/helper.py
@@ -0,0 +1,2 @@
+def double(value):
+    return value * 2
"""
            workspace = CandidateWorkspace.create(source, patch, allowed=("helper.py",))
            try:
                change = workspace.manifest.changes[0]
                self.assertEqual(change.kind, "added")
                self.assertIsNone(change.before_sha256)
                self.assertRegex(change.after_sha256, r"^[0-9a-f]{64}$")
                self.assertTrue((workspace.candidate / "helper.py").is_file())
                self.assertTrue(workspace.rollback())
                self.assertFalse((workspace.candidate / "helper.py").exists())
            finally:
                workspace.cleanup()

    def test_demo_runs_both_cases_and_audits(self):
        """确认演示命令同时覆盖通过和失败两条路径。"""
        result = run_demo(keep=False)
        self.assertTrue(result["normal"]["ok"])
        self.assertTrue(result["normal"]["passed"])
        self.assertTrue(result["normal"]["rolled_back"])
        self.assertTrue(result["failure"]["ok"])
        self.assertFalse(result["failure"]["passed"])
        self.assertTrue(result["failure"]["rolled_back"])
        self.assertNotEqual(
            result["normal"]["manifest"]["digest"],
            result["failure"]["manifest"]["digest"],
        )

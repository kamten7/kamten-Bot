"""用内置示例项目演示候选变更的批准、验证和回滚。"""

import tempfile
from pathlib import Path

from kamten.release.candidates import CandidateWorkspace

# 示例项目故意保留一个可验证的加法错误，候选补丁负责修复它。
SAMPLE_FILES = {
    "calc.py": (
        '"""演示用计算器。"""\n'
        "\n"
        "\n"
        "def add(a, b):\n"
        '    """返回两个数的和。"""\n'
        "    return a - b\n"
    ),
    "test_calc.py": (
        '"""验证演示项目的加法。"""\n'
        "\n"
        "import unittest\n"
        "\n"
        "from calc import add\n"
        "\n"
        "\n"
        "class CalcTests(unittest.TestCase):\n"
        '    """覆盖正常加法。"""\n'
        "\n"
        "    def test_add(self):\n"
        '        """两个正数应相加。"""\n'
        "        self.assertEqual(add(2, 3), 5)\n"
        "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n"
    ),
}

NORMAL_PATCH = """--- a/calc.py
+++ b/calc.py
@@ -4,3 +4,3 @@
 def add(a, b):
     \"\"\"返回两个数的和。\"\"\"
-    return a - b
+    return a + b
"""

FAILING_PATCH = """--- a/calc.py
+++ b/calc.py
@@ -4,3 +4,3 @@
 def add(a, b):
     \"\"\"返回两个数的和。\"\"\"
-    return a - b
+    return a * b
"""

ALLOWED = ("calc.py", "test_calc.py")


def _write_project(root: Path) -> None:
    """把内置示例写入临时项目目录。"""
    for name, content in SAMPLE_FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _run_case(project: Path, patch: str, expected: bool, keep: bool) -> dict:
    """执行一次候选流程，并断言验证结果符合预期。"""
    workspace = CandidateWorkspace.create(project, patch, allowed=ALLOWED)
    workspace.approve(workspace.manifest.digest)
    passed = workspace.verify(timeout=30)
    rolled_back = workspace.rollback()
    result = {
        **workspace.public(),
        "passed": passed,
        "expected": expected,
        "rolled_back": rolled_back,
        "ok": passed is expected and rolled_back,
    }
    if not keep:
        workspace.cleanup()
    if not result["ok"]:
        raise RuntimeError("候选演示未得到预期结果")
    return result


def run_demo(*, keep: bool = True) -> dict:
    """运行正常候选和失败候选，返回带哈希的审计摘要。

    正常候选的修复应通过验证，失败候选应被测试拒绝；两者回滚后都要
    恢复基线哈希。keep 为真时保留临时工作区，便于查看 audit.json。
    """
    project = Path(tempfile.mkdtemp(prefix="kamten-sample-"))
    try:
        _write_project(project)
        normal = _run_case(project, NORMAL_PATCH, True, keep)
        failure = _run_case(project, FAILING_PATCH, False, keep)
    finally:
        if not keep:
            import shutil

            shutil.rmtree(project, ignore_errors=True)
    return {
        "project": str(project),
        "normal": normal,
        "failure": failure,
        "kept": keep,
    }

"""验证固定离线评测集的契约、指标导出和失败判定。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kamten.evaluation import (
    CATEGORIES,
    Evaluation,
    load_dataset,
    run_evaluation,
    write_report,
)
from kamten.evaluation.runner import Dataset


class DatasetTests(unittest.TestCase):
    """固定评测集必须具备足够样本、唯一编号和完整分类。"""

    def test_dataset_contract(self):
        """确认至少三十条固定样本覆盖六个能力面且编号唯一。"""
        dataset = load_dataset()
        self.assertGreaterEqual(len(dataset.cases), 30)
        self.assertEqual(
            len({case["id"] for case in dataset.cases}), len(dataset.cases)
        )
        counts = {
            category: sum(1 for case in dataset.cases if case["category"] == category)
            for category in CATEGORIES
        }
        self.assertEqual(set(counts), set(CATEGORIES))
        self.assertTrue(all(count >= 5 for count in counts.values()), counts)
        self.assertEqual(len(dataset.sha256), 64)


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    """覆盖离线执行、报告字段、两次运行稳定性和实际失败判定。"""

    async def test_offline_run_passes_and_writes_metrics(self):
        """确认全部固定用例通过，并导出调用、延迟和 token 口径。"""
        report = await run_evaluation()
        dataset = load_dataset()
        summary = report["summary"]
        self.assertEqual(report["dataset"]["sha256"], dataset.sha256)
        self.assertEqual(summary["total"], len(dataset.cases))
        self.assertEqual(summary["passed"], len(dataset.cases))
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["success_rate"], 1.0)
        self.assertGreater(summary["model_calls"], 0)
        self.assertGreater(summary["tool_calls"], 0)
        self.assertGreaterEqual(
            summary["latency_ms"]["p95"], summary["latency_ms"]["p50"]
        )
        # 离线模型不报告服务商用量，也没有配置价目，不能编造 token 成本。
        self.assertIsNone(summary["prompt_tokens"])
        self.assertIsNone(summary["completion_tokens"])
        self.assertIsNone(summary["estimated_cost"])
        self.assertFalse(summary["token_usage_complete"])
        self.assertEqual(report["failures"], [])
        for category in CATEGORIES:
            self.assertEqual(report["categories"][category]["failed"], 0)
        for case in report["cases"]:
            self.assertTrue(case["passed"], case["id"])
            self.assertIsInstance(case["trace"], list)
            self.assertTrue(case["trace"], case["id"])
            self.assertGreaterEqual(case["duration_ms"], 0)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "nested" / "report.json"
            write_report(report, target)
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(loaded["summary"], summary)

    async def test_call_counts_repeat_and_wrong_expectation_fails(self):
        """确认调用统计可复现，并确认错误预期会记为失败而不是忽略。"""
        first = await run_evaluation()
        second = await run_evaluation()
        for key in ("total", "passed", "model_calls", "tool_calls"):
            self.assertEqual(first["summary"][key], second["summary"][key])
        original = load_dataset()
        changed = dict(original.cases[0])
        changed["checks"] = [{"path": "reply", "equals": "故意写错的预期"}]
        dataset = Dataset(
            original.name,
            original.version,
            original.description,
            (changed,),
            original.sha256,
        )
        report = await Evaluation(dataset).run()
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertEqual(report["failures"][0]["id"], changed["id"])
        self.assertIn("reply", report["failures"][0]["reasons"][0])

    async def test_control_and_treatment_keep_same_results(self):
        """确认串行对照与并发改动在相同样本上结果、调用口径和数据集摘要一致。"""
        control = await run_evaluation(variant="control")
        treatment = await run_evaluation(variant="treatment")
        self.assertEqual(control["environment"]["variant"], "control")
        self.assertEqual(treatment["environment"]["variant"], "treatment")
        self.assertEqual(control["dataset"]["sha256"], treatment["dataset"]["sha256"])
        for report in (control, treatment):
            self.assertEqual(report["summary"]["failed"], 0)
        for key in ("total", "passed", "model_calls", "tool_calls"):
            self.assertEqual(control["summary"][key], treatment["summary"][key])

    def test_cli_exports_report(self):
        """确认命令行只依赖离线环境即可复跑并写出可解析报告。"""
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "report.json"
            environment = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("KAMTEN_")
            }
            environment["PYTHONIOENCODING"] = "utf-8"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "kamten",
                    "eval",
                    "--output",
                    str(target),
                ],
                cwd=Path(__file__).resolve().parents[1],
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr[-1000:])
            report = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["failed"], 0)
            printed = json.loads(completed.stdout)
            self.assertEqual(printed["output"], str(target))
            self.assertEqual(printed["summary"]["passed"], report["summary"]["total"])

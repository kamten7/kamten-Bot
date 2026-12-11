"""运行发布验证门，按真实退出码判定通过并保留故障制品。

验证门依次执行静态检查、完整测试、干启动和 HTTP 探针。任何一项失败都会
保留完整输出和摘要，禁用探针或缺省探针同样判定失败。
"""

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# 测试输出中没有运行任何用例的常见提示。
COLLECTION = re.compile(r"Ran 0 tests|NO TESTS RAN", re.IGNORECASE)
PROBE_DEADLINE = 15.0


def _digest(text: str) -> str:
    """返回输出内容的 SHA-256，便于在摘要中核对制品。"""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


@dataclass(frozen=True, slots=True)
class Step:
    """验证门中的一步检查。"""

    # 检查名称，用于制品文件名和报告。
    name: str
    # 要执行的参数列表；探针步骤为空。
    argv: tuple[str, ...] | None = None
    # 允许的最长执行秒数。
    timeout: float = 120.0
    # 是否为 HTTP 探针步骤。
    probe: bool = False


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """HTTP 探针的结果。"""

    # 探针是否确认服务就绪。
    passed: bool
    # 可写入制品的简短说明。
    detail: str
    # 探针进程的退出码，服务由探针主动结束时可能为空。
    exit_code: int | None = None
    # 从启动到得到结果经过的毫秒数。
    duration_ms: int = 0


@dataclass(slots=True)
class StepOutcome:
    """一步检查的完整结果，完整输出只写入制品。"""

    name: str
    argv: tuple[str, ...] | None
    probe: bool
    passed: bool
    reason: str | None
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    stdout: str = ""
    stderr: str = ""
    detail: str = ""
    artifact: str = ""

    def public(self) -> dict:
        """返回适合终端和摘要文件的字段。"""
        return {
            "name": self.name,
            "command": list(self.argv) if self.argv is not None else None,
            "probe": self.probe,
            "passed": self.passed,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "stdout_sha256": _digest(self.stdout),
            "stderr_sha256": _digest(self.stderr),
            "detail": self.detail,
            "artifact": self.artifact,
        }


@dataclass(slots=True)
class GateReport:
    """验证门的汇总结果。"""

    passed: bool
    reason: str | None
    project: str
    started_at: str
    finished_at: str
    artifacts: str
    steps: list[StepOutcome] = field(default_factory=list)

    def public(self) -> dict:
        """返回可直接写入 summary.json 的结构。"""
        return {
            "passed": self.passed,
            "reason": self.reason,
            "project": self.project,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "artifacts": self.artifacts,
            "steps": [step.public() for step in self.steps],
        }


def _find_ruff(project: Path) -> str | None:
    """优先使用项目虚拟环境里的 Ruff，找不到时再查询 PATH。"""
    for name in (".venv/Scripts/ruff.exe", ".venv/bin/ruff"):
        candidate = project / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ruff")


def default_steps(project: Path) -> tuple[Step, ...]:
    """返回发布前默认执行的静态检查、测试、干启动和探针。"""
    ruff = _find_ruff(project)
    return (
        Step("style", (ruff, "check", ".") if ruff else None, 60),
        Step("format", (ruff, "format", "--check", ".") if ruff else None, 60),
        Step(
            "tests",
            (sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"),
            300,
        ),
        Step("dry-start", (sys.executable, "-m", "kamten", "doctor"), 30),
        Step("probe", None, 30, probe=True),
    )


def http_probe(project: Path) -> ProbeResult:
    """在临时端口启动网页服务并轮询 /healthz，结束后回收进程。"""
    started = time.monotonic()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    environment = {
        **os.environ,
        "KAMTEN_HOST": "127.0.0.1",
        "PYTHONIOENCODING": "utf-8",
    }
    process = subprocess.Popen(
        (sys.executable, "-m", "kamten", "web", "--port", str(port)),
        cwd=project,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    detail = ""
    try:
        deadline = time.monotonic() + PROBE_DEADLINE
        while time.monotonic() < deadline:
            if process.poll() is not None:
                _, errors = process.communicate(timeout=2)
                detail = "服务提前退出：" + (errors or "").strip()[-300:]
                return ProbeResult(
                    False,
                    detail,
                    process.returncode,
                    round((time.monotonic() - started) * 1000),
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/healthz", timeout=2
                ) as response:
                    body = response.read(400).decode("utf-8", "replace")
                    if response.status == 200:
                        return ProbeResult(
                            True,
                            f"HTTP {response.status} {body}",
                            None,
                            round((time.monotonic() - started) * 1000),
                        )
                    detail = f"HTTP {response.status} {body}"
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
            time.sleep(0.2)
        return ProbeResult(
            False,
            detail or "探针在期限内未就绪",
            None,
            round((time.monotonic() - started) * 1000),
        )
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class ReleaseGate:
    """按顺序执行发布检查，并把每一步输出写入独立制品。"""

    def __init__(
        self,
        project: Path,
        *,
        artifacts: Path | None = None,
        steps: Sequence[Step] | None = None,
        probe: Callable[[Path], ProbeResult] | None = None,
    ) -> None:
        """绑定项目目录；测试可注入步骤和探针实现。"""
        self.project = Path(project).resolve()
        self.steps = tuple(steps) if steps is not None else default_steps(self.project)
        self.probe = probe or http_probe
        now = datetime.now(UTC)
        self.artifacts = (
            Path(artifacts)
            if artifacts is not None
            else self.project / "build" / "release-gate" / now.strftime("%Y%m%d-%H%M%S")
        )

    def _write_artifact(self, index: int, outcome: StepOutcome) -> None:
        """把一步的命令、退出码和完整输出写成可复查的文本。"""
        self.artifacts.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-z0-9_-]+", "-", outcome.name.lower()).strip("-") or "step"
        path = self.artifacts / f"{index:02d}-{safe}.txt"
        path.write_text(
            "\n".join(
                (
                    f"step: {outcome.name}",
                    f"command: {outcome.argv}",
                    f"probe: {outcome.probe}",
                    f"passed: {outcome.passed}",
                    f"reason: {outcome.reason}",
                    f"exit_code: {outcome.exit_code}",
                    f"timed_out: {outcome.timed_out}",
                    f"duration_ms: {outcome.duration_ms}",
                    f"detail: {outcome.detail}",
                    "--- stdout ---",
                    outcome.stdout,
                    "--- stderr ---",
                    outcome.stderr,
                )
            ),
            encoding="utf-8",
        )
        outcome.artifact = str(path)

    def _execute(self, step: Step) -> StepOutcome:
        """执行一步检查并归类失败原因。"""
        started = time.monotonic()
        if step.probe:
            try:
                result = self.probe(self.project)
            except Exception as exc:
                return StepOutcome(
                    step.name,
                    None,
                    True,
                    False,
                    "probe_error",
                    None,
                    False,
                    round((time.monotonic() - started) * 1000),
                    detail=f"探针异常：{type(exc).__name__}",
                )
            return StepOutcome(
                step.name,
                None,
                True,
                result.passed,
                None if result.passed else "probe_failed",
                result.exit_code,
                False,
                result.duration_ms,
                detail=result.detail,
            )
        if step.argv is None:
            return StepOutcome(
                step.name,
                None,
                False,
                False,
                "config_error",
                None,
                False,
                round((time.monotonic() - started) * 1000),
                detail="缺少可执行程序配置",
            )
        executable = Path(step.argv[0])
        if not executable.is_file() and shutil.which(step.argv[0]) is None:
            return StepOutcome(
                step.name,
                step.argv,
                False,
                False,
                "config_error",
                None,
                False,
                round((time.monotonic() - started) * 1000),
                detail="找不到可执行程序",
            )
        try:
            completed = subprocess.run(
                step.argv,
                cwd=self.project,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=step.timeout,
                shell=False,
            )
            exit_code = completed.returncode
            stdout, stderr = completed.stdout, completed.stderr
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            exit_code = None
            timed_out = True
            stdout = exc.stdout if isinstance(exc.stdout, str) else ""
            stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        except OSError as exc:
            return StepOutcome(
                step.name,
                step.argv,
                False,
                False,
                "command_error",
                None,
                False,
                round((time.monotonic() - started) * 1000),
                detail=f"无法启动：{type(exc).__name__}",
            )
        reason = None
        if timed_out:
            reason = "timeout"
        elif step.name == "tests" and COLLECTION.search(stdout + stderr):
            reason = "test_collection"
        elif exit_code != 0 and step.name == "dry-start":
            reason = "config_error"
        elif exit_code != 0:
            reason = "step_failed"
        return StepOutcome(
            step.name,
            step.argv,
            False,
            reason is None and exit_code == 0 and not timed_out,
            reason,
            exit_code,
            timed_out,
            round((time.monotonic() - started) * 1000),
            stdout=stdout,
            stderr=stderr,
        )

    def run(self, *, probe: bool = True) -> GateReport:
        """执行全部检查；probe=False 明确判定为禁用探针失败。"""
        started = datetime.now(UTC).isoformat()
        outcomes: list[StepOutcome] = []
        for index, step in enumerate(self.steps, start=1):
            if step.probe and not probe:
                outcome = StepOutcome(
                    step.name,
                    None,
                    True,
                    False,
                    "probe_disabled",
                    None,
                    False,
                    0,
                    detail="探针被禁用",
                )
            else:
                outcome = self._execute(step)
            self._write_artifact(index, outcome)
            outcomes.append(outcome)
        if probe and not any(step.probe for step in self.steps):
            outcome = StepOutcome(
                "probe",
                None,
                True,
                False,
                "probe_missing",
                None,
                False,
                0,
                detail="验证门没有配置探针",
            )
            self._write_artifact(len(outcomes) + 1, outcome)
            outcomes.append(outcome)
        if not probe and not any(step.probe for step in self.steps):
            outcome = StepOutcome(
                "probe",
                None,
                True,
                False,
                "probe_disabled",
                None,
                False,
                0,
                detail="探针被禁用",
            )
            self._write_artifact(len(outcomes) + 1, outcome)
            outcomes.append(outcome)
        failed = next((step for step in outcomes if not step.passed), None)
        report = GateReport(
            passed=failed is None,
            reason=failed.reason if failed is not None else None,
            project=str(self.project),
            started_at=started,
            finished_at=datetime.now(UTC).isoformat(),
            artifacts=str(self.artifacts),
            steps=outcomes,
        )
        summary = self.artifacts / "summary.json"
        summary.write_text(
            json.dumps(report.public(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return report

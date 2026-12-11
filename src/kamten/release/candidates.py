"""在临时工作区校验候选补丁，并在批准后隔离验证与回滚。

候选补丁只允许修改项目内明确授权的文件。验证通过前不会改动原项目，
每一步的清单、哈希和结果都会写入工作区的 audit.json。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

# 复制项目时跳过的运行产物和版本库目录。
IGNORED = (
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".ruff_cache",
    "build",
    "dist",
    "media-data",
)
# 单个候选文件的大小上限，防止补丁把仓库撑大。
MAX_FILE_BYTES = 256 * 1024
# 标准 unified diff 的 hunk 头。
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
EMPTY = "/dev/null"


class CandidateError(ValueError):
    """表示候选补丁无法校验、应用、批准或验证。"""


@dataclass(frozen=True, slots=True)
class Change:
    """候选清单中的一个文件改动。"""

    # 相对项目根目录的 POSIX 路径。
    path: str
    # 改动类型：added、modified 或 deleted。
    kind: str
    # 改动前文件的 SHA-256，新增文件为空。
    before_sha256: str | None
    # 改动后文件的 SHA-256，删除文件为空。
    after_sha256: str | None
    # 改动前的字节数。
    before_bytes: int
    # 改动后的字节数。
    after_bytes: int

    def public(self) -> dict:
        """转换为可写入审计记录的结构。"""
        return {
            "path": self.path,
            "kind": self.kind,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "before_bytes": self.before_bytes,
            "after_bytes": self.after_bytes,
        }


@dataclass(frozen=True, slots=True)
class Manifest:
    """一次候选变更的完整清单和摘要。"""

    # 按路径排序的改动列表。
    changes: tuple[Change, ...]
    # 对规范化清单计算的 SHA-256，批准时必须原样匹配。
    digest: str

    def public(self) -> dict:
        """返回审计和命令行可展示的清单。"""
        return {
            "digest": self.digest,
            "changes": [change.public() for change in self.changes],
        }


@dataclass(frozen=True, slots=True)
class _Hunk:
    """解析后的单个 diff 片段。"""

    # 原文件起始行号，空文件新增时为 0。
    old_start: int
    # 原文件片段行数。
    old_count: int
    # 新文件片段行数。
    new_count: int
    # 每行首字符和去掉标记后的文本。
    body: tuple[tuple[str, str], ...]


def _sha256(data: bytes) -> str:
    """返回字节内容的 SHA-256 摘要。"""
    return hashlib.sha256(data).hexdigest()


def _hash_file(path: Path) -> str | None:
    """返回文件的 SHA-256，文件不存在时为空。"""
    if not path.is_file():
        return None
    return _sha256(path.read_bytes())


def _header_path(line: str) -> str:
    """从 diff 文件头中取出相对路径，去掉 a/ 和 b/ 前缀。"""
    raw = line[4:].strip().split("\t", 1)[0].split(" ", 1)[0]
    if raw == EMPTY:
        return raw
    if raw.startswith(("a/", "b/")):
        raw = raw[2:]
    return raw


def _safe_path(path: str, allowed: Sequence[str] | None) -> PurePosixPath:
    """校验补丁路径位于项目内，并符合授权的文件范围。"""
    if not path or path == EMPTY:
        raise CandidateError("补丁缺少目标文件路径")
    relative = PurePosixPath(path.replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise CandidateError(f"补丁路径越出项目范围：{path}")
    if any(part in IGNORED for part in relative.parts):
        raise CandidateError(f"补丁不能修改运行产物或版本库目录：{path}")
    text = relative.as_posix()
    if allowed is not None:
        permitted = any(
            text == item or text.startswith(item.rstrip("/") + "/") for item in allowed
        )
        if not permitted:
            raise CandidateError(f"补丁路径不在允许范围内：{text}")
    return relative


def _parse_hunks(lines: list[str], start: int) -> tuple[list[_Hunk], int]:
    """从 hunk 头开始解析片段，直到下一个文件或片段。"""
    hunks: list[_Hunk] = []
    index = start
    while index < len(lines):
        match = HUNK.match(lines[index])
        if match is None:
            break
        old_start, old_count, new_count = (
            int(match.group(1)),
            int(match.group(2) or "1"),
            int(match.group(4) or "1"),
        )
        body: list[tuple[str, str]] = []
        index += 1
        while index < len(lines):
            line = lines[index]
            if line.startswith("@@") or (
                line.startswith("--- ")
                and index + 1 < len(lines)
                and lines[index + 1].startswith("+++ ")
            ):
                break
            if line.startswith("\\"):
                index += 1
                continue
            tag = line[:1] if line else " "
            if tag not in {" ", "+", "-"}:
                raise CandidateError("补丁包含无法识别的行")
            body.append((tag, line[1:]))
            index += 1
        old_lines = sum(1 for tag, _ in body if tag in {" ", "-"})
        new_lines = sum(1 for tag, _ in body if tag in {" ", "+"})
        if old_lines != old_count or new_lines != new_count:
            raise CandidateError("补丁片段行数与文件头不一致")
        hunks.append(_Hunk(old_start, old_count, new_count, tuple(body)))
    return hunks, index


def parse_patch(text: str) -> list[tuple[str, str, list[_Hunk]]]:
    """解析 unified diff，返回每段的新旧路径和片段。"""
    if "\x00" in text:
        raise CandidateError("不支持二进制补丁")
    lines = text.splitlines()
    sections: list[tuple[str, str, list[_Hunk]]] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("--- "):
            index += 1
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise CandidateError("补丁缺少文件头路径")
        old_path = _header_path(lines[index])
        new_path = _header_path(lines[index + 1])
        hunks, index = _parse_hunks(lines, index + 2)
        if not hunks:
            raise CandidateError("补丁文件没有改动片段")
        sections.append((old_path, new_path, hunks))
    if not sections:
        raise CandidateError("没有找到可应用的补丁")
    return sections


def _apply_hunks(lines: list[str], hunks: list[_Hunk]) -> list[str]:
    """按原文件行号依次应用片段，任何上下文不符都拒绝整份补丁。"""
    result: list[str] = []
    position = 0
    for hunk in hunks:
        start = 0 if hunk.old_start == 0 else hunk.old_start - 1
        if start < position or start > len(lines):
            raise CandidateError("补丁片段顺序或行号无效")
        result.extend(lines[position:start])
        position = start
        for tag, text in hunk.body:
            if tag in {" ", "-"}:
                if position >= len(lines) or lines[position] != text:
                    raise CandidateError("补丁上下文与原文件不一致")
                if tag == " ":
                    result.append(lines[position])
                position += 1
            else:
                result.append(text)
    result.extend(lines[position:])
    return result


def _join_lines(lines: list[str]) -> str:
    """把行列表还原为以换行结尾的文本。"""
    return "\n".join(lines) + ("\n" if lines else "")


def _copy_project(project: Path, target: Path) -> None:
    """复制项目并跳过运行产物，保证候选从同一基线开始。"""
    shutil.copytree(
        project,
        target,
        ignore=shutil.ignore_patterns(*IGNORED),
        symlinks=False,
    )


class CandidateWorkspace:
    """管理一次候选补丁的临时基线、候选目录和审计记录。"""

    def __init__(
        self,
        root: Path,
        project: Path,
        baseline: Path,
        candidate: Path,
        manifest: Manifest,
        allowed: Sequence[str] | None,
    ) -> None:
        """保存工作区路径和已计算的清单。"""
        self.root = root
        self.project = project
        self.baseline = baseline
        self.candidate = candidate
        self.manifest = manifest
        self.allowed = allowed
        self.approval: str | None = None
        self.verification: dict | None = None
        self.rolled_back = False
        self.steps: list[dict] = []

    @property
    def audit_path(self) -> Path:
        """返回审计文件位置。"""
        return self.root / "audit.json"

    @classmethod
    def create(
        cls,
        project: Path,
        patch: str,
        *,
        allowed: Sequence[str] | None = None,
        parent: Path | None = None,
    ) -> "CandidateWorkspace":
        """复制项目、应用补丁并生成待批准的变更清单。

        project 为源项目目录；patch 为 unified diff 文本；allowed 为空时允许
        项目内全部普通文件，但仍拒绝版本库、运行产物和越界路径。
        """
        source = Path(project).resolve()
        if not source.is_dir():
            raise CandidateError("候选项目目录不存在")
        root = Path(tempfile.mkdtemp(prefix="kamten-candidate-", dir=parent))
        baseline = root / "baseline"
        candidate = root / "candidate"
        try:
            _copy_project(source, baseline)
            _copy_project(source, candidate)
            changes: list[Change] = []
            seen: set[str] = set()
            for old_path, new_path, hunks in parse_patch(patch):
                target = _safe_path(
                    new_path if new_path != EMPTY else old_path, allowed
                )
                if target.as_posix() in seen:
                    raise CandidateError(f"补丁重复修改同一文件：{target}")
                seen.add(target.as_posix())
                before_file = baseline / target
                after_file = candidate / target
                if before_file.is_symlink() or after_file.is_symlink():
                    raise CandidateError("补丁不能修改符号链接")
                before_exists = before_file.is_file()
                before = before_file.read_bytes() if before_exists else b""
                if len(before) > MAX_FILE_BYTES:
                    raise CandidateError("原文件超过候选大小限制")
                try:
                    before_text = before.decode("utf-8")
                except UnicodeDecodeError:
                    raise CandidateError("不支持非 UTF-8 文件") from None
                after_lines = _apply_hunks(before_text.splitlines(), hunks)
                after_text = "" if new_path == EMPTY else _join_lines(after_lines)
                after = after_text.encode("utf-8")
                if len(after) > MAX_FILE_BYTES:
                    raise CandidateError("候选文件超过大小限制")
                if new_path == EMPTY:
                    after_file.unlink(missing_ok=True)
                    kind = "deleted"
                    after_bytes = 0
                    after_hash = None
                else:
                    after_file.parent.mkdir(parents=True, exist_ok=True)
                    after_file.write_bytes(after)
                    kind = "modified" if before_exists else "added"
                    after_bytes = len(after)
                    after_hash = _sha256(after)
                changes.append(
                    Change(
                        target.as_posix(),
                        kind,
                        _sha256(before) if before_exists else None,
                        after_hash,
                        len(before) if before_exists else 0,
                        after_bytes,
                    )
                )
            if not changes:
                raise CandidateError("补丁没有产生文件改动")
            ordered = tuple(sorted(changes, key=lambda item: item.path))
            canonical = json.dumps(
                [change.public() for change in ordered],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            manifest = Manifest(ordered, _sha256(canonical.encode("utf-8")))
            workspace = cls(root, source, baseline, candidate, manifest, allowed)
            workspace._record(
                "manifest",
                {
                    "digest": manifest.digest,
                    "changes": len(manifest.changes),
                    "project": str(source),
                },
            )
            return workspace
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            raise

    def _record(self, step: str, detail: dict) -> None:
        """追加审计步骤并立即落盘，便于失败后复核。"""
        self.steps.append(
            {
                "step": step,
                "at": datetime.now(UTC).isoformat(),
                "detail": detail,
            }
        )
        payload = {
            "workspace": str(self.root),
            "project": str(self.project),
            "allowed": list(self.allowed) if self.allowed is not None else None,
            "manifest": self.manifest.public(),
            "approval": self.approval,
            "verification": self.verification,
            "rolled_back": self.rolled_back,
            "steps": self.steps,
        }
        self.audit_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def approve(self, digest: str) -> None:
        """按变更清单摘要完成人工批准，摘要不符时拒绝。"""
        if digest.strip() != self.manifest.digest:
            raise CandidateError("批准摘要与变更清单不一致")
        self.approval = self.manifest.digest
        self._record("approve", {"digest": self.approval})

    def verify(
        self,
        command: Sequence[str] | None = None,
        *,
        timeout: float = 60,
    ) -> bool:
        """在候选目录运行隔离验证，返回是否以零退出码结束。

        未完成批准、命令为空或超时都会记录失败；命令参数不会拼接成 shell。
        """
        if self.approval != self.manifest.digest:
            raise CandidateError("候选变更尚未批准")
        argv = list(
            command
            or (
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                ".",
                "-p",
                "test_*.py",
                "-v",
            )
        )
        if not argv or timeout <= 0:
            raise CandidateError("验证命令或超时无效")
        # 隔离验证不继承模型密钥、令牌等应用配置，但保留系统运行所需变量。
        blocked = ("KAMTEN_", "OPENAI", "ANTHROPIC", "GITHUB_TOKEN", "GH_TOKEN")
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith(blocked)
        }
        environment.update(
            PYTHONIOENCODING="utf-8",
            PYTHONDONTWRITEBYTECODE="1",
        )
        started = datetime.now(UTC)
        timed_out = False
        try:
            completed = subprocess.run(
                argv,
                cwd=self.candidate,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
            )
            exit_code = completed.returncode
            stdout, stderr = completed.stdout, completed.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = None
            stdout = exc.stdout if isinstance(exc.stdout, str) else ""
            stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        passed = exit_code == 0 and not timed_out
        self.verification = {
            "command": argv,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "passed": passed,
            "started_at": started.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            "stdout_sha256": _sha256(stdout.encode("utf-8")),
            "stderr_sha256": _sha256(stderr.encode("utf-8")),
            "stdout_tail": stdout[-1200:],
            "stderr_tail": stderr[-1200:],
        }
        self._record(
            "verify",
            {
                "command": argv,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "passed": passed,
                "stdout_sha256": self.verification["stdout_sha256"],
                "stderr_sha256": self.verification["stderr_sha256"],
            },
        )
        return passed

    def rollback(self) -> bool:
        """用基线副本覆盖候选目录，并核对清单中的改动已恢复。"""
        if not self.baseline.is_dir():
            raise CandidateError("基线目录不存在，无法回滚")
        shutil.rmtree(self.candidate, ignore_errors=True)
        _copy_project(self.baseline, self.candidate)
        mismatches = []
        for change in self.manifest.changes:
            current = _hash_file(self.candidate / change.path)
            if current != change.before_sha256:
                mismatches.append(change.path)
        self.rolled_back = not mismatches
        self._record(
            "rollback",
            {
                "restored": self.rolled_back,
                "mismatches": mismatches,
                "candidate": str(self.candidate),
            },
        )
        if mismatches:
            raise CandidateError("回滚后文件哈希与基线不一致")
        self._record(
            "rollback_verified",
            {"changes": len(self.manifest.changes), "restored": True},
        )
        return True

    def public(self) -> dict:
        """返回演示和测试可断言的结果快照。"""
        return {
            "workspace": str(self.root),
            "manifest": self.manifest.public(),
            "approval": self.approval,
            "verification": self.verification,
            "rolled_back": self.rolled_back,
            "audit": str(self.audit_path),
        }

    def cleanup(self) -> None:
        """删除整个临时工作区。调用后审计文件不再存在。"""
        shutil.rmtree(self.root, ignore_errors=True)

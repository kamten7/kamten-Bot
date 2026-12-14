"""执行固定离线评测集，汇总成功率、调用次数、延迟和用量并导出报告。"""

import asyncio
import hashlib
import json
import math
import platform
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from time import perf_counter
from typing import Any

from PIL import Image

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import Tool, builtin_tools
from kamten.application.conversation import (
    Conversation,
    IncomingMessage,
    MemoryStore,
    Message,
    Role,
    utc_now,
)
from kamten.evaluation.support import (
    BrokenTrace,
    CaseStats,
    CountingImageProvider,
    CountingModel,
    CountingRegistry,
    DelayedCaptioner,
    EvalJournal,
    EvalTaskStore,
    FlakyProvider,
    FlakyStreamProvider,
    RecordingModel,
    ScriptedModel,
)
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider
from kamten.media.images import Picture, decode_picture
from kamten.media.jobs import ImageJobs
from kamten.media.vision import Vision
from kamten.memory.embedding import terms
from kamten.memory.journal import JournalMemory
from kamten.models.client import ModelError
from kamten.models.offline import OfflineModel
from kamten.models.routing import RoutedModel
from kamten.observability.trace import mask, redact
from kamten.tasks.worker import TaskExecutor, Worker

# 固定评测集的六个能力面，报告按此顺序输出分类指标。
CATEGORIES = ("普通问答", "工具链", "记忆", "图像", "后台任务", "失败恢复")


@dataclass(frozen=True, slots=True)
class Dataset:
    """已校验的固定评测集及其原始文件摘要。"""

    # 数据集名称，用于报告中区分不同评测集。
    name: str
    # 数据集版本，内容变更时应递增。
    version: str
    # 数据集用途的简短说明。
    description: str
    # 按固定顺序执行的用例元组。
    cases: tuple[dict[str, Any], ...]
    # 原始 JSON 文件的 SHA-256，便于核对对照实验使用同一批样本。
    sha256: str


def load_dataset(path: Path | None = None) -> Dataset:
    """读取并校验随包提供的固定评测集，拒绝重复编号或未知分类。"""
    source = path or Path(__file__).with_name("cases.json")
    raw = source.read_bytes()
    data = json.loads(raw)
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("评测集没有用例")
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("评测用例必须是对象")
        identifier = case.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError("评测用例编号缺失或重复")
        seen.add(identifier)
        if case.get("category") not in CATEGORIES:
            raise ValueError("评测用例分类无效")
        if not isinstance(case.get("scenario"), str) or not isinstance(
            case.get("input"), dict
        ):
            raise ValueError("评测用例缺少场景或输入")
        if not isinstance(case.get("checks"), list):
            raise ValueError("评测用例缺少判定条件")
    return Dataset(
        str(data.get("name") or "kamten-offline-core"),
        str(data.get("version") or "1"),
        str(data.get("description") or ""),
        tuple(cases),
        hashlib.sha256(raw).hexdigest(),
    )


def _percentile(values: list[float], fraction: float) -> float:
    """按最近秩法计算延迟分位数，避免小样本线性插值产生虚构观测值。"""
    ordered = sorted(values)
    rank = max(1, math.ceil(len(ordered) * fraction))
    return round(ordered[rank - 1], 3)


def _summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总一组用例的通过率、调用次数、延迟和可取得的 token 用量。"""
    total = len(results)
    passed = sum(1 for result in results if result["passed"])
    durations = [float(result["duration_ms"]) for result in results]
    prompts = [result["prompt_tokens"] for result in results]
    completions = [result["completion_tokens"] for result in results]
    prompt_reported = [value for value in prompts if value is not None]
    completion_reported = [value for value in completions if value is not None]
    prompt_tokens = sum(prompt_reported) if prompt_reported else None
    completion_tokens = sum(completion_reported) if completion_reported else None
    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "success_rate": round(passed / total, 4) if total else 0.0,
        "model_calls": sum(result["model_calls"] for result in results),
        "tool_calls": sum(result["tool_calls"] for result in results),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": (
            prompt_tokens + completion_tokens
            if prompt_tokens is not None and completion_tokens is not None
            else None
        ),
        "token_usage_complete": bool(results)
        and all(value is not None for value in prompts + completions),
        "estimated_cost": None,
        "latency_ms": {
            "p50": _percentile(durations, 0.5) if durations else None,
            "p95": _percentile(durations, 0.95) if durations else None,
            "mean": round(sum(durations) / total, 3) if total else None,
            "max": round(max(durations), 3) if durations else None,
        },
    }


def _check(observation: dict[str, Any], checks: list[dict[str, Any]]) -> list[str]:
    """按固定条件判定观测结果，返回所有未满足项而不是在首个失败处停止。"""
    reasons = []
    for check in checks:
        path = str(check.get("path") or "")
        if path not in observation:
            reasons.append(f"缺少观测字段 {path}")
            continue
        actual = observation[path]
        if "equals" in check and actual != check["equals"]:
            reasons.append(
                f"{path} 应为 {redact(str(check['equals']), 120)}，"
                f"实际为 {redact(str(actual), 120)}"
            )
        elif "contains" in check and str(check["contains"]) not in str(actual):
            reasons.append(
                f"{path} 未包含 {redact(str(check['contains']), 120)}，"
                f"实际为 {redact(str(actual), 160)}"
            )
        elif "not_contains" in check and str(check["not_contains"]) in str(actual):
            reasons.append(f"{path} 不应包含 {redact(str(check['not_contains']), 120)}")
    return reasons


def _picture(color: str, size: list[int] | tuple[int, ...]) -> Picture:
    """生成指定颜色和尺寸的 PNG，并按正式入口校验为图片对象。"""
    output = BytesIO()
    Image.new("RGB", (int(size[0]), int(size[1])), color).save(output, format="PNG")
    return decode_picture(output.getvalue())


def write_report(report: dict[str, Any], path: Path) -> None:
    """把完整 JSON 报告写入目标路径，并按需创建上级目录。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


class Evaluation:
    """串联固定用例、真实核心组件和确定性替身，生成可重复比较的结果。"""

    def __init__(self, dataset: Dataset | None = None) -> None:
        """载入默认数据集或使用调用方提供的已校验数据集。"""
        self.dataset = dataset or load_dataset()
        self._scenarios = {
            "offline_reply": self._offline_reply,
            "offline_multi_turn": self._offline_multi_turn,
            "offline_stream": self._offline_stream,
            "offline_isolated": self._offline_isolated,
            "offline_tool": self._offline_tool,
            "scripted_tools": self._scripted_tools,
            "memory_dialogue": self._memory_dialogue,
            "image_jobs": self._image_jobs,
            "vision_caption_batch": self._vision_caption_batch,
            "task_execute": self._task_execute,
            "task_worker": self._task_worker,
            "failure_chat_retry": self._failure_chat_retry,
            "failure_stream_retry": self._failure_stream_retry,
            "failure_route_fallback": self._failure_route_fallback,
            "failure_circuit_recovery": self._failure_circuit_recovery,
            "failure_trace_write": self._failure_trace_write,
            "failure_tool_exception": self._failure_tool_exception,
            "failure_empty_reply": self._failure_empty_reply,
        }

    def _offline_loop(
        self,
        stats: CaseStats,
        *,
        allowed: frozenset[str] = frozenset({"count_text", "current_time"}),
        max_rounds: int = 4,
        timeout: float = 3.0,
    ) -> ToolLoop:
        """组装带调用计数的离线工具循环，复用正式的工具与模型实现。"""
        return ToolLoop(
            CountingModel(OfflineModel(), stats),
            CountingRegistry(builtin_tools(), stats),
            lambda: allowed,
            max_rounds=max_rounds,
            timeout=timeout,
        )

    async def _offline_reply(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """发送一条普通消息，返回回复和落库历史。"""
        store = MemoryStore()
        conversation = Conversation(self._offline_loop(stats), store)
        incoming = IncomingMessage(f"web:eval-{case['id']}", case["input"]["text"])
        reply = await conversation.reply(incoming)
        history = await store.load(incoming.session_id)
        return {
            "reply": reply.message.text,
            "history_len": len(history),
            "history_user": history[0].text,
        }

    async def _offline_multi_turn(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """连续发送多条消息，确认历史顺序和最近一轮回复。"""
        store = MemoryStore()
        conversation = Conversation(self._offline_loop(stats), store)
        scope = f"web:eval-{case['id']}"
        replies = []
        for text in case["input"]["texts"]:
            reply = await conversation.reply(IncomingMessage(scope, text))
            replies.append(reply.message.text)
        return {
            "first_reply": replies[0],
            "second_reply": replies[-1],
            "history_len": len(await store.load(scope)),
        }

    async def _offline_stream(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """接收增量并核对拼接结果与最终落库回复一致。"""
        store = MemoryStore()
        conversation = Conversation(self._offline_loop(stats), store)
        chunks: list[str] = []

        async def emit(chunk: str) -> None:
            """收集一个来自正式流式链路的正文片段。"""
            chunks.append(chunk)

        incoming = IncomingMessage(f"web:eval-{case['id']}", case["input"]["text"])
        reply = await conversation.reply(incoming, on_delta=emit)
        return {
            "reply": reply.message.text,
            "stream_join": "".join(chunks),
            "chunk_count": len(chunks),
            "history_len": len(await store.load(incoming.session_id)),
        }

    async def _offline_isolated(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """在同一实例内交替处理两个会话，确认历史互不串入。"""
        store = MemoryStore()
        conversation = Conversation(self._offline_loop(stats), store)
        first = case["input"]["first"]
        second = case["input"]["second"]
        reply_a = await conversation.reply(
            IncomingMessage("web:eval-isolated-a", first)
        )
        reply_b = await conversation.reply(
            IncomingMessage("web:eval-isolated-b", second)
        )
        history_a = await store.load("web:eval-isolated-a")
        history_b = await store.load("web:eval-isolated-b")
        return {
            "reply_a": reply_a.message.text,
            "reply_b": reply_b.message.text,
            "history_a_text": "\n".join(item.text for item in history_a),
            "history_b_text": "\n".join(item.text for item in history_b),
            "history_a_len": len(history_a),
            "history_b_len": len(history_b),
        }

    async def _offline_tool(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """通过正式会话入口触发字符统计工具并读取最终回答。"""
        conversation = Conversation(self._offline_loop(stats), MemoryStore())
        incoming = IncomingMessage(f"web:eval-{case['id']}", case["input"]["text"])
        reply = await conversation.reply(incoming)
        return {"reply": reply.message.text}

    async def _scripted_tools(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """按脚本发出多轮或多调用，再核对回传顺序、错误恢复和预算限制。"""
        source = case["input"]
        script = ScriptedModel(source["script"])
        allowed = frozenset(source.get("allowed", ("count_text", "current_time")))
        loop = ToolLoop(
            CountingModel(script, stats),
            CountingRegistry(builtin_tools(), stats),
            lambda: allowed,
            max_rounds=int(source.get("max_rounds", 4)),
            max_calls=int(source.get("max_calls", 12)),
            timeout=float(source.get("timeout", 3)),
        )
        user = Message("eval-user", Role.USER, "按固定脚本执行", utc_now())
        error_kind = ""
        reply = ""
        try:
            reply = await loop.respond((user,))
        except ModelError as exc:
            error_kind = exc.kind
        statuses = []
        if script.requests:
            for item in script.requests[-1][0]:
                if item.role == "tool":
                    payload = json.loads(item.content or "{}")
                    statuses.append(str(payload.get("status", "")))
        return {
            "reply": reply,
            "error_kind": error_kind,
            "statuses": "|".join(statuses),
        }

    async def _memory_dialogue(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """通过真实记忆组合器注入笔记，并核对主体隔离和落库内容。"""
        source = case["input"]
        notes = [
            (str(item["subject"]), str(item["content"]))
            for item in source.get("notes", [])
        ]
        journal = EvalJournal(notes)

        async def retrieve(subject: str, text: str) -> tuple[str, ...]:
            """按共同词元召回该主体较早的笔记，模拟正式检索返回的精简摘录。"""
            tokens = set(terms(text))
            found = [
                note
                for note in journal.all_notes(subject)
                if tokens & set(terms(note.content))
            ]
            found.sort(key=lambda note: note.created_at, reverse=True)
            return tuple(note.content[:350] for note in found[:3])

        recorder = RecordingModel(source.get("reply", "记住了。"))
        store = MemoryStore()
        conversation = Conversation(
            CountingModel(recorder, stats),
            store,
            memory=JournalMemory(journal, retrieve),
        )
        incoming = IncomingMessage(source["scope"], source["query"], "eval")
        reply = await conversation.reply(incoming)
        history = await store.load(incoming.session_id)
        received = recorder.received[-1] if recorder.received else ()
        return {
            "reply": reply.message.text,
            "references": "\n".join(reply.references),
            "reference_count": len(reply.references),
            "history_len": len(history),
            "history_text": "\n".join(item.text for item in history),
            "system_prompt_present": any(
                item.role == "system" and "长期记忆" in (item.content or "")
                for item in received
            ),
            "summarize_calls": journal.summarize_calls,
        }

    async def _image_jobs(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """执行生成、编辑、重复提交或冲突提交，返回作业状态和结果图片信息。"""
        source = case["input"]
        operation = source["operation"]
        observation: dict[str, Any] = {
            "state": "",
            "output_kind": "",
            "width": 0,
            "height": 0,
            "provider_calls": 0,
            "same_path": False,
            "error_kind": "",
        }
        with tempfile.TemporaryDirectory(prefix="kamten-eval-image-") as directory:
            provider = CountingImageProvider(OfflineImageProvider())
            jobs = ImageJobs(Archive(Path(directory)), provider, timeout=2)
            scope = "eval:image:" + case["id"]
            key = source.get("key", "artifact")
            reference = None
            if operation == "edit":
                spec = source["reference"]
                reference = _picture(str(spec["color"]), spec.get("size", [12, 9]))
            try:
                first = await jobs.run(scope, key, source["prompt"], reference)
                if operation == "conflict":
                    try:
                        await jobs.run(scope, key, source["other_prompt"], reference)
                    except ValueError:
                        observation["error_kind"] = "conflict"
                if operation == "idempotent":
                    second = await jobs.run(scope, key, source["prompt"], reference)
                    observation["same_path"] = first.output == second.output
                observation["state"] = first.state
                if first.output is not None:
                    image = decode_picture(first.output.read_bytes())
                    observation.update(
                        output_kind=image.kind,
                        width=image.size[0],
                        height=image.size[1],
                    )
            finally:
                observation["provider_calls"] = provider.calls
        stats.event(
            "image",
            observation["state"] or "failed",
            provider_calls=provider.calls,
            error_kind=observation["error_kind"],
            output_kind=observation["output_kind"],
        )
        return observation

    async def _vision_caption_batch(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """用可控延迟的描述替身准备多张图片，衡量并发是否改变顺序和结果。"""
        source = case["input"]
        pictures = []
        captions: dict[str, str] = {}
        failures: set[str] = set()
        fail_indexes = set(source.get("fail_indexes", []))
        for index, spec in enumerate(source["pictures"]):
            picture = _picture(str(spec["color"]), spec.get("size", [16, 12]))
            pictures.append(picture)
            captions[picture.digest] = str(spec["caption"])
            if index in fail_indexes:
                failures.add(picture.digest)
        captioner = DelayedCaptioner(
            captions, failures, float(source["delay_ms"]) / 1000
        )
        vision = Vision(CountingModel(captioner, stats), parallel=variant != "control")
        prepared = await vision.prepare(
            source.get("text", "看看这些图片"), tuple(pictures)
        )
        return {"prepared": prepared, "picture_count": len(pictures)}

    async def _task_execute(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """直接执行任务处理器，核对联调、离线整理和模型工具三条路径的产物。"""
        source = case["input"]
        store = EvalTaskStore()
        await store.submit(
            "eval:tasks",
            source["prompt"],
            kind=source.get("kind", "text"),
            delay=int(source.get("delay", 0)),
        )
        claimed = await store.claim(1)
        assert claimed is not None
        model = (
            CountingModel(OfflineModel(), stats)
            if source.get("mode") == "model"
            else None
        )
        result = await TaskExecutor(model).execute(claimed)
        stats.event(
            "task",
            "done",
            kind=source.get("kind", "text"),
            result_chars=len(result),
        )
        return {"result": result}

    async def _task_worker(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """在内存队列上运行真实执行器与 Worker，覆盖完成、超时、取消和租约回收。"""
        source = case["input"]
        mode = source["mode"]
        store = EvalTaskStore()
        worker = Worker(
            store,
            TaskExecutor(None),
            concurrency=1,
            heartbeat=0.005,
            lease=0.1,
        )
        if mode == "lease_recovery":
            task = await store.submit(
                "eval:tasks", "租约恢复验证", kind="demo", max_attempts=2
            )
            lost = await store.claim(-1)
            assert lost is not None
            recovered_count = await store.recover()
            requeued = store.get(task.id)
            assert requeued is not None
            second = await store.claim(1)
            assert second is not None
            await worker._run_claimed(second)
            final = store.get(task.id)
            assert final is not None
            stats.event(
                "task",
                final.state.value,
                attempts=final.attempts,
                recovered=recovered_count,
            )
            return {
                "recovered": recovered_count,
                "state": final.state.value,
                "attempts": final.attempts,
                "events": "|".join(store.events),
            }
        if mode == "model_failure":
            worker = Worker(
                store,
                TaskExecutor(
                    CountingModel(
                        FlakyProvider("worker-fail", failures=1, kind="network"),
                        stats,
                    )
                ),
                concurrency=1,
                heartbeat=0.005,
                lease=0.1,
            )
            task = await store.submit("eval:tasks", "交给模型的任务", kind="text")
        elif mode == "timeout":
            task = await store.submit(
                "eval:tasks", "超时验证", kind="demo", timeout=0.02, delay=1
            )
        elif mode == "cancel":
            task = await store.submit(
                "eval:tasks", "取消验证", kind="demo", timeout=1, delay=1
            )
        else:
            task = await store.submit(
                "eval:tasks", source.get("prompt", "验收任务"), kind="demo", delay=0
            )
        claimed = await store.claim(1)
        assert claimed is not None
        if mode == "cancel":
            running = asyncio.create_task(worker._run_claimed(claimed))
            await asyncio.sleep(0.005)
            await store.cancel("eval:tasks", task.id)
            await running
        else:
            await worker._run_claimed(claimed)
        final = store.get(task.id)
        assert final is not None
        stats.event(
            "task",
            final.state.value,
            attempts=final.attempts,
            detail=final.detail or "",
        )
        return {
            "state": final.state.value,
            "detail": final.detail or "",
            "result": final.result or "",
        }

    async def _failure_chat_retry(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """第一次模型请求失败不写入历史，使用同一请求编号重试后成功落库。"""
        provider = FlakyProvider("retry-eval", failures=1, reply="重试成功")
        store = MemoryStore()
        conversation = Conversation(CountingModel(provider, stats), store)
        incoming = IncomingMessage(
            "web:eval-retry", "请回复", "eval", request_id="retry-turn"
        )
        error_kind = ""
        try:
            await conversation.reply(incoming)
        except ModelError as exc:
            error_kind = exc.kind
        after_failure = await store.load(incoming.session_id)
        reply = await conversation.reply(incoming)
        history = await store.load(incoming.session_id)
        return {
            "error_kind": error_kind,
            "after_failure_history": len(after_failure),
            "retry_reply": reply.message.text,
            "history_len": len(history),
            "history_ids": "|".join(item.id for item in history),
        }

    async def _failure_stream_retry(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """流式回复在已输出片段后失败时丢弃半轮内容，下一次请求重新生成。"""
        provider = FlakyStreamProvider()
        store = MemoryStore()
        loop = ToolLoop(
            CountingModel(provider, stats),
            CountingRegistry(builtin_tools(), stats),
            lambda: frozenset({"count_text", "current_time"}),
            timeout=3,
        )
        conversation = Conversation(loop, store)
        incoming = IncomingMessage("web:eval-stream-retry", "请流式回复", "eval")
        chunks: list[str] = []

        async def emit(chunk: str) -> None:
            """收集一次流式请求已下发的正文片段。"""
            chunks.append(chunk)

        error_kind = ""
        try:
            await conversation.reply(incoming, on_delta=emit)
        except ModelError as exc:
            error_kind = exc.kind
        partial = "".join(chunks)
        after_failure = await store.load(incoming.session_id)
        chunks.clear()
        reply = await conversation.reply(incoming, on_delta=emit)
        return {
            "error_kind": error_kind,
            "partial": partial,
            "after_failure_history": len(after_failure),
            "retry_reply": reply.message.text,
            "history_len": len(await store.load(incoming.session_id)),
        }

    async def _failure_route_fallback(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """首选线路返回服务端错误时转用备用线路并保留各自调用次数。"""
        primary = FlakyProvider(
            "primary", failures=99, kind="server", status=503, reply="不可用"
        )
        backup = FlakyProvider("backup", reply="备用线路返回")
        router = RoutedModel(
            (
                CountingModel(primary, stats),
                CountingModel(backup, stats),
            ),
            retries=0,
            retry_delay=0,
            failure_limit=1,
            cooldown=10,
        )
        result = await router.complete(())
        return {
            "reply": result.message.content or "",
            "primary_calls": primary.calls,
            "backup_calls": backup.calls,
        }

    async def _failure_circuit_recovery(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """首选线路熔断后在冷却窗口跳过，窗口结束放行试探并恢复。"""
        primary = FlakyProvider(
            "primary",
            failures=1,
            kind="server",
            status=500,
            reply="主线路恢复",
        )
        backup = FlakyProvider("backup", reply="备用线路")
        clock = {"now": 0.0}
        router = RoutedModel(
            (
                CountingModel(primary, stats),
                CountingModel(backup, stats),
            ),
            retries=0,
            retry_delay=0,
            failure_limit=1,
            cooldown=10,
            clock=lambda: clock["now"],
        )
        first = (await router.complete(())).message.content or ""
        second = (await router.complete(())).message.content or ""
        clock["now"] = 10.5
        third = (await router.complete(())).message.content or ""
        return {
            "first": first,
            "second": second,
            "third": third,
            "primary_calls": primary.calls,
            "backup_calls": backup.calls,
        }

    async def _failure_trace_write(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """轨迹写入每次失败时仍正常回复，并确认已尝试写入。"""
        store = MemoryStore()
        trace = BrokenTrace()
        conversation = Conversation(
            CountingModel(OfflineModel(), stats), store, trace=trace
        )
        incoming = IncomingMessage("web:eval-trace", "你好", "eval")
        reply = await conversation.reply(incoming)
        return {
            "reply": reply.message.text,
            "history_len": len(await store.load(incoming.session_id)),
            "trace_attempts": trace.attempts,
        }

    async def _failure_tool_exception(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """工具抛出普通异常时转成失败结果回传模型，模型仍可给出最终回复。"""

        async def explode(arguments: dict[str, Any]) -> None:
            """始终抛出执行错误，用于验证工具层的异常隔离。"""
            raise RuntimeError("eval tool failed")

        tool = Tool(
            "explode",
            "评测用异常工具",
            {"type": "object", "properties": {}, "additionalProperties": False},
            explode,
        )
        script = ScriptedModel(
            [
                {"calls": [{"id": "explode-1", "name": "explode", "arguments": {}}]},
                {"content": "已容错"},
            ]
        )
        loop = ToolLoop(
            CountingModel(script, stats),
            CountingRegistry(builtin_tools(tool), stats),
            lambda: frozenset({"explode"}),
            timeout=3,
        )
        user = Message("eval-tool-failure", Role.USER, "调用故障工具", utc_now())
        reply = await loop.respond((user,))
        statuses = []
        for item in script.requests[-1][0]:
            if item.role == "tool":
                statuses.append(json.loads(item.content or "{}").get("status", ""))
        return {"reply": reply, "statuses": "|".join(statuses)}

    async def _failure_empty_reply(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """模型只返回空白时报告响应无效，不把空回复写入历史。"""
        provider = FlakyProvider("empty", reply="   ")
        store = MemoryStore()
        conversation = Conversation(CountingModel(provider, stats), store)
        incoming = IncomingMessage("web:eval-empty", "请回复", "eval")
        error_kind = ""
        try:
            await conversation.reply(incoming)
        except ModelError as exc:
            error_kind = exc.kind
        return {
            "error_kind": error_kind,
            "history_len": len(await store.load(incoming.session_id)),
        }

    async def _run_case(
        self, case: dict[str, Any], stats: CaseStats, variant: str
    ) -> dict[str, Any]:
        """调用用例指定场景并补上统一的调用次数观测字段。"""
        scenario = self._scenarios.get(case["scenario"])
        if scenario is None:
            raise ValueError("未知评测场景：" + case["scenario"])
        observation = await scenario(case, stats, variant)
        observation.setdefault("model_calls", stats.model_calls)
        observation.setdefault("tool_calls", stats.tool_calls)
        return observation

    async def run(self, *, variant: str = "default") -> dict[str, Any]:
        """运行全部固定用例，返回包含逐例轨迹、分类统计和失败信息的结果。"""
        if variant not in {"default", "control", "treatment"}:
            raise ValueError("评测变体必须是 default、control 或 treatment")
        started = perf_counter()
        results: list[dict[str, Any]] = []
        for case in self.dataset.cases:
            stats = CaseStats()
            case_started = perf_counter()
            error = ""
            try:
                observation = await self._run_case(case, stats, variant)
                observation["model_calls"] = stats.model_calls
                observation["tool_calls"] = stats.tool_calls
            except Exception as exc:
                observation = {}
                error = redact(f"{type(exc).__name__}: {exc}", 240)
            reasons = _check(observation, case["checks"])
            if error:
                reasons.insert(0, "运行异常：" + error)
            duration = round((perf_counter() - case_started) * 1000, 3)
            results.append(
                {
                    "id": case["id"],
                    "category": case["category"],
                    "passed": not reasons,
                    "duration_ms": duration,
                    "model_calls": stats.model_calls,
                    "tool_calls": stats.tool_calls,
                    "prompt_tokens": stats.prompt_tokens,
                    "completion_tokens": stats.completion_tokens,
                    "failure_reasons": reasons,
                    "trace": mask(stats.events),
                }
            )
        categories = {
            category: _summary(
                [result for result in results if result["category"] == category]
            )
            for category in CATEGORIES
        }
        return {
            "schema": 1,
            "dataset": {
                "name": self.dataset.name,
                "version": self.dataset.version,
                "description": self.dataset.description,
                "sha256": self.dataset.sha256,
                "samples": len(self.dataset.cases),
            },
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "duration_ms": round((perf_counter() - started) * 1000, 3),
            "environment": {
                "python": platform.python_version(),
                "platform": sys.platform,
                "model": "offline-eval-deterministic",
                "persistence": "in-memory-evaluation-adapters",
                "variant": variant,
                "token_pricing": None,
            },
            "summary": _summary(results),
            "categories": categories,
            "failures": [
                {
                    "id": result["id"],
                    "category": result["category"],
                    "reasons": result["failure_reasons"],
                }
                for result in results
                if not result["passed"]
            ],
            "cases": results,
        }


async def run_evaluation(
    dataset: Dataset | None = None, *, variant: str = "default"
) -> dict[str, Any]:
    """使用默认或指定数据集运行评测，control 串行描述，treatment 并发描述。"""
    return await Evaluation(dataset).run(variant=variant)

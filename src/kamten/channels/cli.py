"""解析命令行参数，并启动配置检查、聊天或 QQ 服务。"""

import argparse
import asyncio
import json
import logging
import math
import os
from pathlib import Path

from kamten.application.bootstrap import build_conversation
from kamten.application.conversation import Conversation, IncomingMessage, MemoryStore
from kamten.channels.qq.runtime import QQSettings, load_qq_settings, run_qq
from kamten.channels.web.debug import (
    DebugView,
    configured_export,
    configured_retention,
)
from kamten.channels.web.history import WebHistory
from kamten.channels.web.routes import WebPanel
from kamten.channels.web.server import serve
from kamten.media.archive import Archive
from kamten.media.creation import OfflineImageProvider, configured_creator
from kamten.media.jobs import ImageJobs
from kamten.config.settings import Settings, SettingsError, load_settings
from kamten.focus.modes import Focus
from kamten.focus.studio import Studio
from kamten.identity.person import subject_for
from kamten.media.commands import register_media, run_media
from kamten.media.images import IMAGE_BUDGET, PictureCache
from kamten.media.vision import configured_vision
from kamten.memory.embedding import configured_embedder
from kamten.memory.journal import Journal, JournalMemory, maintain_idle
from kamten.memory.search import MemorySearch
from kamten.models.client import ModelError
from kamten.models.routing import RoutedModel, configured_router
from kamten.observability.logging import setup_logging
from kamten.observability.trace import MemoryTrace, PostgresTrace
from kamten.persona.energy import (
    MemoryEnergyStore,
    Persona,
    PostgresEnergyStore,
    load_persona,
)
from kamten.persona.relationship import JournalRelationship
from kamten.storage.cache import open_cache
from kamten.tasks.commands import register_tasks, run_tasks
from kamten.tasks.store import TaskStore
from kamten.tasks.worker import TaskExecutor, Worker
from kamten.workshop.runner import Runner
from kamten.workshop.store import Workshop
from kamten.storage.postgres import (
    PostgresStore,
    StorageError,
    check_postgres,
    open_postgres,
)

LOGGER = logging.getLogger(__name__)


async def converse(conversation: Conversation, incoming: IncomingMessage) -> None:
    """在终端边接收边打印回复，模型不支持流式时退回整段输出。

    打字机效果来自逐段写出，不额外插入延时；管道重定向时输出内容与整段回复一致。
    """
    printed = False

    async def emit(chunk: str) -> None:
        """把一段正文直接写到标准输出，不换行。"""
        nonlocal printed
        printed = True
        print(chunk, end="", flush=True)

    reply = await conversation.reply(incoming, on_delta=emit)
    if printed:
        print()
    else:
        print(reply.message.text)


async def run_chat(
    text: str | None,
    session: str,
    conversation: Conversation,
    *,
    offline: bool,
    image_paths: tuple[Path, ...] = (),
) -> None:
    """运行单条消息或交互会话。text 为空时持续读取终端输入。"""
    if image_paths:
        if len(image_paths) > IMAGE_BUDGET:
            raise ValueError("每轮最多处理 3 张图片")
        cache = PictureCache()
        pictures = tuple([await cache.load(path) for path in image_paths])
        text = await configured_vision(os.environ).prepare(text or "", pictures)
        await converse(conversation, IncomingMessage(session, text, images=pictures))
        return
    if text is not None:
        await converse(conversation, IncomingMessage(session, text))
        return
    print("kamten-Bot · 离线对话" if offline else "kamten-Bot · 对话")
    while True:
        try:
            text = input("> ")
        except EOFError:
            return
        if text.strip():
            await converse(conversation, IncomingMessage(session, text))


async def run_configured(
    args: argparse.Namespace,
    settings: Settings,
    model: RoutedModel | None,
    qq_settings: QQSettings | None,
) -> None:
    """在同一个异步事件循环中组装数据库与会话通道。"""
    async with (
        open_postgres(settings.database_url) as pool,
        open_cache(settings.redis_url) as cache,
    ):
        LOGGER.info(
            "存储：%s",
            "PostgreSQL 已连接，会话历史与记忆持久化"
            if pool
            else "进程内历史，重启后不保留",
        )
        LOGGER.info(
            "缓存：%s",
            "Redis 已连接，用于召回结果缓存"
            if cache
            else "未启用，召回结果每次重新计算",
        )
        journal = Journal(pool) if pool is not None else None
        search = (
            MemorySearch(journal, configured_embedder(os.environ), cache)
            if journal is not None
            else None
        )
        energy_store = (
            PostgresEnergyStore(pool) if pool is not None else MemoryEnergyStore()
        )
        # 关系阶段靠已保存的记忆推算，没有数据库时按刚认识处理。
        persona = Persona(
            load_persona(os.environ),
            energy_store,
            relationship=JournalRelationship(journal) if journal is not None else None,
        )
        store = PostgresStore(pool) if pool is not None else MemoryStore()
        tasks = TaskStore(pool) if pool is not None else None
        trace = (
            (PostgresTrace(pool) if pool is not None else MemoryTrace())
            if args.command in {"api", "web"}
            else None
        )
        focus = (
            Focus(int(os.getenv("KAMTEN_FOCUS_IDLE_SECONDS", "120")))
            if args.command in {"api", "web"}
            else None
        )
        conversation = build_conversation(
            model,
            max_rounds=args.max_rounds,
            timeout=args.turn_timeout,
            store=store,
            memory=JournalMemory(journal, search.context)
            if journal is not None
            else None,
            persona=persona,
            tasks=tasks,
            focus=focus,
            trace=trace,
            search=search,
        )
        LOGGER.info(
            "记忆：%s",
            "长期记忆、向量检索与空闲摘要" if journal is not None else "仅进程内历史",
        )
        LOGGER.info(
            "后台任务：%s",
            "PostgreSQL 队列已启用"
            if tasks is not None
            else "未启用（需要 database_url）",
        )
        LOGGER.info(
            "调试轨迹：%s",
            "PostgreSQL kamten_turn_trace"
            if isinstance(trace, PostgresTrace)
            else ("内存（重启后清空）" if trace is not None else "未启用"),
        )
        LOGGER.info("模型：%s", "离线模拟" if model is None else "OpenAI 兼容线路")
        LOGGER.info(
            "会话上限：max_rounds=%d turn_timeout=%.1fs",
            args.max_rounds,
            args.turn_timeout,
        )
        if args.command in {"api", "web"}:
            provider = configured_creator(os.environ)
            root = Path(os.getenv("KAMTEN_MEDIA_ROOT") or "media-data")
            archive = Archive(root)
            jobs = ImageJobs(archive, provider)
            history = WebHistory(pool)

            async def ready() -> None:
                """检查容器部署是否已经连上数据库与缓存。"""
                if pool is not None:
                    await pool.fetchval("SELECT 1")
                if cache is not None:
                    await cache.check()

            debug = DebugView(
                history,
                store,
                tasks,
                journal,
                trace,
                pool=pool,
                retention_days=configured_retention(),
                export_enabled=configured_export(),
            )
            panel = WebPanel(
                history,
                store,
                conversation,
                persona,
                configured_vision(os.environ),
                offline=model is None,
                journal=journal,
                search=search,
                jobs=jobs,
                studio=Studio(archive, jobs),
                runner=Runner(Workshop(pool), tasks)
                if pool is not None and tasks is not None
                else None,
                offline_images=isinstance(provider, OfflineImageProvider),
                tasks=tasks,
                focus=focus,
                debug=debug,
                health=ready,
            )
            async with maintain_idle(journal):
                host = os.getenv("KAMTEN_HOST", "127.0.0.1").strip()
                if host not in {"127.0.0.1", "0.0.0.0"}:
                    raise ValueError("KAMTEN_HOST 只支持 127.0.0.1 或 0.0.0.0")
                await serve(
                    panel,
                    args.port,
                    host=host,
                    serve_assets=args.command == "web",
                )
        elif qq_settings is not None:
            switch = model.switch_preferred if model else lambda: False
            LOGGER.info("QQ 通道：正在连接 OneBot 网关")
            async with maintain_idle(journal):
                await run_qq(
                    qq_settings,
                    conversation,
                    switch_model=switch,
                    persona=persona,
                    tasks=tasks,
                )
        else:
            session = settings.session if args.session is None else args.session
            await run_chat(
                args.text,
                session,
                conversation,
                offline=model is None,
                image_paths=tuple(args.image),
            )


async def run_memory(args: argparse.Namespace, settings: Settings) -> None:
    """处理本地命令行发起的笔记写入、查看和会话删除。"""
    if settings.database_url is None:
        raise StorageError("记忆命令需要配置 PostgreSQL")
    session = args.session or settings.session
    async with (
        open_postgres(settings.database_url) as pool,
        open_cache(settings.redis_url) as cache,
    ):
        journal = Journal(pool)
        # 笔记和删除都作用在"人"身上，命令行和网页共用同一份记忆。
        subject = subject_for(session)
        if args.memory_action == "note":
            await journal.add_note(session, subject, args.text)
            print("已保存笔记")
        elif args.memory_action == "list":
            for item in await journal.recent(subject):
                print(f"{item.kind}  {item.content}")
        elif args.memory_action == "search":
            search = MemorySearch(journal, configured_embedder(os.environ), cache)
            for hit in await search.search(subject, args.text):
                print(
                    f"{hit.item.kind}  {hit.score.total:.4f}  词={hit.score.keyword_rank}  向量={hit.score.semantic_rank}  {hit.item.content}"
                )
        elif args.yes:
            await journal.forget(session, subject)
            print("已删除该会话的历史和这个人的全部记忆")
        else:
            raise ValueError("删除会话需要 --yes")


async def run_worker(
    settings: Settings, model: RoutedModel | None, concurrency: int
) -> None:
    """运行独立的任务执行器，持续等待 PostgreSQL 队列。"""
    if settings.database_url is None:
        raise StorageError("后台 worker 需要配置 PostgreSQL")
    async with open_postgres(settings.database_url) as pool:
        worker = Worker(TaskStore(pool), TaskExecutor(model), concurrency=concurrency)
        LOGGER.info("后台 worker 已启动，并发数 %d", concurrency)
        print(f"后台 worker 已启动，并发数 {concurrency}", flush=True)
        await worker.run()


async def check_storage(settings: Settings) -> None:
    """分别检查已配置的 PostgreSQL 与 Redis 服务。"""
    if settings.database_url is None and settings.redis_url is None:
        raise StorageError("未配置中间件")
    if settings.database_url is not None:
        await check_postgres(settings.database_url)
        print("kamten-Bot PostgreSQL 与 pgvector 正常")
    async with open_cache(settings.redis_url) as cache:
        if cache is not None:
            await cache.check()
            print("kamten-Bot Redis 正常")


def main(argv: list[str] | None = None) -> int:
    """读取配置并运行选定命令，返回进程退出状态。

    argv 为空时使用进程的命令行参数。用户主动中断时返回 130。
    """
    parser = argparse.ArgumentParser(prog="kamten")
    parser.add_argument("--config", type=Path, help="读取指定的 TOML 配置")
    commands = parser.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="检查运行配置")
    doctor.add_argument("--qq", action="store_true", help="同时检查 OneBot 配置")
    doctor.add_argument("--storage", action="store_true", help="检查已配置的数据库连接")
    chat = commands.add_parser("chat", help="开始对话")
    chat.add_argument("text", nargs="?")
    chat.add_argument("--session")
    chat.add_argument(
        "--image", type=Path, action="append", default=[], help="附加一张本地图片"
    )
    qq = commands.add_parser("qq", help="启动 QQ 聊天通道")
    browser = commands.add_parser("web", help="启动本地浏览器界面")
    browser.add_argument("--port", type=int, default=8765)
    backend = commands.add_parser("api", help="启动独立的本机后端 API")
    backend.add_argument("--port", type=int, default=8766)
    register_media(commands)
    register_tasks(commands)
    worker = commands.add_parser("worker", help="执行持久化后台任务")
    worker.add_argument("--concurrency", type=int, default=2)
    release = commands.add_parser("release", help="演示受控候选变更")
    release_actions = release.add_subparsers(dest="release_action", required=True)
    release_actions.add_parser("demo", help="运行正常和失败候选演示")
    gate = release_actions.add_parser("gate", help="运行发布验证门")
    gate.add_argument("--project", type=Path, default=Path("."))
    gate.add_argument("--artifacts", type=Path)
    evaluation = commands.add_parser("eval", help="运行固定离线评测并导出指标")
    evaluation.add_argument(
        "--output",
        type=Path,
        default=Path("build/evaluation/latest.json"),
        help="JSON 评测报告的输出位置",
    )
    evaluation.add_argument(
        "--variant",
        choices=("default", "control", "treatment"),
        default="default",
        help="对照变体：control 使用串行图片描述，treatment 使用并发描述",
    )
    memory = commands.add_parser("memory", help="管理持久记忆")
    actions = memory.add_subparsers(dest="memory_action", required=True)
    note = actions.add_parser("note", help="保存一条会话笔记")
    note.add_argument("text")
    listing = actions.add_parser("list", help="查看会话记忆")
    lookup = actions.add_parser("search", help="检索同一会话的长期记忆")
    lookup.add_argument("text")
    forget = actions.add_parser("forget", help="删除会话历史和记忆")
    forget.add_argument("--yes", action="store_true")
    for action in (note, listing, lookup, forget):
        action.add_argument("--session")
    for command in (chat, qq, browser, backend):
        command.add_argument("--max-rounds", type=int, default=4)
        command.add_argument("--turn-timeout", type=float, default=30)

    args = parser.parse_args(argv)
    if args.command == "eval":
        from kamten.evaluation import run_evaluation, write_report

        report = asyncio.run(run_evaluation(variant=args.variant))
        write_report(report, args.output)
        print(
            json.dumps(
                {
                    "dataset": report["dataset"],
                    "summary": report["summary"],
                    "categories": report["categories"],
                    "failures": report["failures"],
                    "output": str(args.output),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if report["summary"]["failed"] == 0 else 1
    try:
        settings = load_settings(args.config, os.environ)
        model = configured_router({**settings.model_env, **os.environ})
        qq_settings = None
        if args.command == "qq" or (args.command == "doctor" and args.qq):
            qq_settings = load_qq_settings(os.environ)
    except (SettingsError, ValueError) as exc:
        parser.error(str(exc))

    log_file = setup_logging(settings.log_level, role=args.command)
    LOGGER.info("kamten-Bot 启动 command=%s", args.command)
    LOGGER.info(
        "配置：文件=%s 级别=%s 数据库=%s 缓存=%s 模型=%s",
        args.config or "默认值",
        settings.log_level,
        "已配置" if settings.database_url else "未配置",
        "已配置" if settings.redis_url else "未配置",
        "在线" if model else "离线模拟",
    )
    LOGGER.info(
        "日志：控制台%s",
        f" + {log_file}" if log_file else "（文件日志已关闭，KAMTEN_LOG_FILE 可恢复）",
    )
    if args.command == "doctor":
        if args.storage:
            try:
                asyncio.run(check_storage(settings))
            except (StorageError, TimeoutError) as exc:
                parser.error(str(exc) or "中间件检查超时")
        if qq_settings:
            print("kamten-Bot OneBot 配置正常")
        print("kamten-Bot 模型配置正常" if model else "kamten-Bot 离线配置正常")
        return 0

    try:
        if args.command == "task":
            asyncio.run(run_tasks(args, settings.database_url, settings.session))
            return 0
        if args.command == "release":
            if args.release_action == "gate":
                from kamten.release.gate import ReleaseGate

                report = ReleaseGate(args.project, artifacts=args.artifacts).run()
                print(json.dumps(report.public(), ensure_ascii=False, indent=2))
                print(
                    "发布验证门通过。"
                    if report.passed
                    else f"发布验证门未通过：{report.reason}"
                )
                return 0 if report.passed else 1
            from kamten.release.demo import run_demo

            print("正常候选应通过验证，失败候选应被测试拒绝，随后都回滚到基线。")
            print(json.dumps(run_demo(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "worker":
            asyncio.run(run_worker(settings, model, args.concurrency))
            LOGGER.info("后台 worker 已退出")
            return 0
        if args.command == "media":
            asyncio.run(run_media(args, settings.session))
            return 0
        if args.command == "memory":
            asyncio.run(run_memory(args, settings))
            return 0
        if args.command in {"api", "web"} and not 1 <= args.port <= 65535:
            raise ValueError("HTTP 端口须在 1 至 65535 之间")
        if not 1 <= args.max_rounds <= 20:
            raise ValueError("--max-rounds 必须在 1 至 20 之间")
        if not math.isfinite(args.turn_timeout) or args.turn_timeout <= 0:
            raise ValueError("--turn-timeout 必须是有限正数")
        asyncio.run(run_configured(args, settings, model, qq_settings))
    except (ValueError, ModelError, StorageError) as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        return 130
    return 0

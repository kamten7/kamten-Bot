import argparse
import asyncio
import logging
import math
import os
from pathlib import Path

from kamten.conversation import Conversation, IncomingMessage, MemoryStore
from kamten.model import ModelError
from kamten.offline import OfflineModel
from kamten.qq_runtime import load_qq_settings, run_qq
from kamten.routing import ChatProvider, configured_router
from kamten.settings import SettingsError, load_settings
from kamten.tool_loop import ToolLoop
from kamten.tools import builtin_tools


def build_conversation(
    model: ChatProvider | None, *, max_rounds: int, timeout: float
) -> Conversation:
    tools = ToolLoop(
        model or OfflineModel(),
        builtin_tools(),
        lambda: frozenset({"count_text", "current_time"}),
        max_rounds=max_rounds,
        timeout=timeout,
    )
    return Conversation(tools, MemoryStore())


async def run_chat(
    text: str | None, session: str, conversation: Conversation, *, offline: bool
) -> None:
    if text is not None:
        reply = await conversation.reply(IncomingMessage(session, text))
        print(reply.message.text)
        return
    print("kamten-Bot · 离线对话" if offline else "kamten-Bot · 对话")
    while True:
        try:
            text = input("> ")
        except EOFError:
            return
        if text.strip():
            reply = await conversation.reply(IncomingMessage(session, text))
            print(reply.message.text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kamten")
    parser.add_argument("--config", type=Path, help="读取指定的 TOML 配置")
    commands = parser.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="检查运行配置")
    doctor.add_argument("--qq", action="store_true", help="同时检查 OneBot 配置")
    chat = commands.add_parser("chat", help="开始对话")
    chat.add_argument("text", nargs="?")
    chat.add_argument("--session")
    qq = commands.add_parser("qq", help="启动 QQ 聊天通道")
    for command in (chat, qq):
        command.add_argument("--max-rounds", type=int, default=4)
        command.add_argument("--turn-timeout", type=float, default=30)

    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config, os.environ)
        model = configured_router(os.environ)
        qq_settings = None
        if args.command == "qq" or (args.command == "doctor" and args.qq):
            qq_settings = load_qq_settings(os.environ)
    except (SettingsError, ValueError) as exc:
        parser.error(str(exc))

    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(message)s")
    if args.command == "doctor":
        if qq_settings:
            print("kamten-Bot OneBot 配置正常")
        print("kamten-Bot 模型配置正常" if model else "kamten-Bot 离线配置正常")
        return 0

    try:
        if not 1 <= args.max_rounds <= 20:
            raise ValueError("--max-rounds 必须在 1 至 20 之间")
        if not math.isfinite(args.turn_timeout) or args.turn_timeout <= 0:
            raise ValueError("--turn-timeout 必须是有限正数")
        conversation = build_conversation(
            model, max_rounds=args.max_rounds, timeout=args.turn_timeout
        )
        if qq_settings is not None:
            switch = model.switch_preferred if model else lambda: False
            asyncio.run(run_qq(qq_settings, conversation, switch_model=switch))
        else:
            session = settings.session if args.session is None else args.session
            asyncio.run(
                run_chat(args.text, session, conversation, offline=model is None)
            )
    except (ValueError, ModelError) as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        return 130
    return 0

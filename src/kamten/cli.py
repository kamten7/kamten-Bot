import argparse
import asyncio
import logging
import os
from pathlib import Path

from kamten.conversation import Conversation, IncomingMessage, MemoryStore
from kamten.offline import OfflineModel
from kamten.settings import SettingsError, load_settings


async def run_chat(text: str | None, session: str) -> None:
    conversation = Conversation(OfflineModel(), MemoryStore())
    if text is not None:
        reply = await conversation.reply(IncomingMessage(session, text))
        print(reply.message.text)
        return
    print("kamten-Bot · 离线对话")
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
    commands.add_parser("doctor", help="检查离线运行配置")
    chat = commands.add_parser("chat", help="开始离线对话")
    chat.add_argument("text", nargs="?")
    chat.add_argument("--session")

    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config, os.environ)
    except SettingsError as exc:
        parser.error(str(exc))

    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(message)s")
    if args.command == "doctor":
        print("kamten-Bot 离线配置正常")
        return 0

    session = settings.session if args.session is None else args.session
    try:
        asyncio.run(run_chat(args.text, session))
    except ValueError as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        return 130
    return 0

import argparse
import asyncio
import logging
import os
from pathlib import Path

from kamten.conversation import (
    Conversation,
    ConversationModel,
    IncomingMessage,
    MemoryStore,
)
from kamten.model import ModelError
from kamten.offline import OfflineModel
from kamten.routing import configured_router
from kamten.settings import SettingsError, load_settings


async def run_chat(
    text: str | None, session: str, model: ConversationModel | None = None
) -> None:
    conversation = Conversation(model or OfflineModel(), MemoryStore())
    if text is not None:
        reply = await conversation.reply(IncomingMessage(session, text))
        print(reply.message.text)
        return
    print("kamten-Bot · 离线对话" if model is None else "kamten-Bot · 对话")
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
    commands.add_parser("doctor", help="检查运行配置")
    chat = commands.add_parser("chat", help="开始对话")
    chat.add_argument("text", nargs="?")
    chat.add_argument("--session")

    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config, os.environ)
        model = configured_router(os.environ)
    except (SettingsError, ValueError) as exc:
        parser.error(str(exc))

    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(message)s")
    if args.command == "doctor":
        print("kamten-Bot 模型配置正常" if model else "kamten-Bot 离线配置正常")
        return 0

    session = settings.session if args.session is None else args.session
    try:
        asyncio.run(run_chat(args.text, session, model))
    except (ValueError, ModelError) as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        return 130
    return 0

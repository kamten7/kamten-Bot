"""提供本地媒体管理命令。"""

import argparse
import asyncio
import os
from pathlib import Path

from kamten.media.archive import Archive
from kamten.media.stickers import StickerShelf
from kamten.memory.embedding import configured_embedder


def register_media(subcommands) -> None:
    """注册素材导入、选取、反馈和清理命令。"""
    media = subcommands.add_parser("media", help="管理表情与图片产物")
    media.add_argument(
        "--root",
        type=Path,
        default=Path(os.getenv("KAMTEN_MEDIA_ROOT") or "media-data"),
    )
    media.add_argument("--session")
    actions = media.add_subparsers(dest="media_action", required=True)
    importer = actions.add_parser("sticker-import")
    importer.add_argument("path", type=Path)
    importer.add_argument("label")
    lookup = actions.add_parser("sticker-pick")
    lookup.add_argument("text")
    feedback = actions.add_parser("sticker-vote")
    feedback.add_argument("id")
    feedback.add_argument("score", type=int, choices=(-1, 1))
    remove = actions.add_parser("sticker-remove")
    remove.add_argument("id")


async def run_media(args: argparse.Namespace, default_scope: str) -> None:
    """执行一项本地素材操作，只读取指定会话的记录。"""
    scope = args.session or default_scope
    shelf = StickerShelf(Archive(args.root), configured_embedder(os.environ))
    if args.media_action == "sticker-import":
        item = await asyncio.to_thread(shelf.import_file, scope, args.path, args.label)
        print(item.id, item.path)
    elif args.media_action == "sticker-pick":
        item = await shelf.pick(scope, args.text)
        print(f"{item.id} {item.path}" if item else "没有合适的表情")
    elif args.media_action == "sticker-vote":
        print(
            "已记录反馈"
            if shelf.vote(scope, args.id, args.score)
            else "此项没有可用的反馈机会"
        )
    else:
        print("已移除素材" if shelf.remove(scope, args.id) else "未找到素材")

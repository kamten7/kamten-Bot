"""提供本地媒体管理命令。"""

import argparse
import asyncio
import os
import shutil
from uuid import uuid4
from pathlib import Path

from kamten.media.archive import Archive
from kamten.media.creation import configured_creator
from kamten.media.images import PictureCache
from kamten.media.jobs import ImageJobs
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
    generate = actions.add_parser("generate", help="生成图片或按参考图编辑")
    generate.add_argument("text")
    generate.add_argument("--reference", type=Path)
    generate.add_argument("--id")
    generate.add_argument("--output", type=Path)
    for action in ("job", "cancel"):
        actions.add_parser(action).add_argument("id")


def export_image(source: Path, destination: Path) -> None:
    """以独占方式创建导出文件，保留用户已有文件。"""
    with source.open("rb") as origin, destination.open("xb") as target:
        shutil.copyfileobj(origin, target)


async def run_image_job(args: argparse.Namespace, archive: Archive, scope: str) -> None:
    """提交图像请求、查询作业、取消或导出结果。"""
    jobs = ImageJobs(archive, configured_creator(os.environ))
    if args.media_action == "generate":
        reference = (
            await PictureCache().load(args.reference) if args.reference else None
        )
        job = await jobs.run(scope, args.id or uuid4().hex, args.text, reference)
        if job.output and args.output:
            try:
                await asyncio.to_thread(export_image, job.output, args.output)
            except FileExistsError:
                raise ValueError("导出目标已存在") from None
        print(
            job.id,
            job.state,
            args.output if job.output and args.output else job.output or "",
        )
        if job.state != "done":
            raise ValueError("图片作业未完成")
    elif args.media_action == "job":
        job = jobs.status(scope, args.id)
        print(f"{job.id} {job.state} {job.output or ''}" if job else "未找到作业")
    else:
        print("已取消" if jobs.cancel(scope, args.id) else "没有可取消的作业")


async def run_media(args: argparse.Namespace, default_scope: str) -> None:
    """执行一项本地素材操作，只读取指定会话的记录。"""
    scope = args.session or default_scope
    archive = Archive(args.root)
    if args.media_action in {"generate", "job", "cancel"}:
        await run_image_job(args, archive, scope)
        return
    shelf = StickerShelf(archive, configured_embedder(os.environ))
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

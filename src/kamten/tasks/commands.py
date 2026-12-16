"""为命令行和会话提供后台任务入口。"""

import argparse
import hashlib
import json

from kamten.agent.tools import Tool
from kamten.application.conversation import active_task_turn
from kamten.storage.postgres import StorageError, open_postgres
from kamten.tasks.notices import NoticeStore
from kamten.tasks.store import TaskStore


def register_tasks(commands) -> None:
    """注册入队、查询和取消命令。"""
    tasks = commands.add_parser("task", help="管理持久后台任务")
    tasks.add_argument("--scope", help="指定任务会话，默认使用本地会话")
    actions = tasks.add_subparsers(dest="task_action", required=True)
    submit = actions.add_parser("submit", help="提交待后台完成的工作")
    submit.add_argument("text")
    submit.add_argument("--demo-seconds", type=int, help="使用无需模型的联调任务")
    submit.add_argument("--timeout", type=int, default=60)
    submit.add_argument("--attempts", type=int, default=1)
    actions.add_parser("list")
    actions.add_parser("inbox")
    for name in ("status", "result", "cancel", "ack"):
        actions.add_parser(name).add_argument("id")


async def run_tasks(
    args: argparse.Namespace, database_url: str | None, default_scope: str
) -> None:
    """执行一项本地任务操作。"""
    if database_url is None:
        raise StorageError("后台任务需要配置 PostgreSQL")
    scope = args.scope or default_scope
    async with open_postgres(database_url) as pool:
        store = TaskStore(pool)
        action = args.task_action
        notices = NoticeStore(store)
        if action == "submit":
            demo = args.demo_seconds is not None
            task = await store.submit(
                scope,
                args.text,
                kind="demo" if demo else "text",
                delay=args.demo_seconds or 0,
                timeout=args.timeout,
                max_attempts=args.attempts,
            )
            print(task.id)
        elif action == "list":
            print(
                json.dumps(
                    [task.public() for task in await store.recent(scope)],
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif action == "inbox":
            print(
                json.dumps(
                    [task.public() for task in await notices.pending(scope)],
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif action == "ack":
            if not await notices.acknowledge(scope, args.id):
                raise ValueError("当前会话没有这条待确认通知")
            print("已确认")
        elif action == "cancel":
            if not await store.cancel(scope, args.id):
                raise ValueError("找不到可取消的任务")
            print("已取消")
        else:
            task = await store.get(scope, args.id)
            if task is None:
                raise ValueError("找不到当前会话中的任务")
            if action == "result":
                if task.result is None:
                    raise ValueError(
                        "任务状态为 " + task.state.value + "，暂无可读取的产物"
                    )
                print(task.result)
            else:
                print(
                    json.dumps(
                        {
                            **task.public(),
                            "events": await store.events(scope, task.id),
                            "notification": await notices.state(scope, task.id),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )


def delegation_tools(store: TaskStore) -> tuple[Tool, ...]:
    """构造按程序当前会话限权的委托、列表与详情查询工具。"""

    async def delegate(args: dict) -> dict:
        """将明确委托的文字工作入队，不等待 worker 完成。"""
        turn = active_task_turn.get()
        if turn is None:
            return {"error": "缺少活动会话"}
        scope, message = turn
        text = args["text"]
        key = message + ":" + hashlib.sha256(text.strip().encode()).hexdigest()
        task = await store.submit(scope, text, request_key=key)
        return {"id": task.id, "state": task.state.value}

    async def status(args: dict) -> dict:
        """读取当前会话的任务状态和结果摘录。"""
        turn = active_task_turn.get()
        task = await store.get(turn[0], args["id"]) if turn else None
        if task is None:
            return {"error": "找不到当前会话中的任务"}
        return {
            "id": task.id,
            "state": task.state.value,
            "excerpt": (task.result or "")[:1200],
        }

    async def recent(args: dict) -> dict:
        """返回当前会话最近五个任务，让用户无需记住任务编号。"""
        turn = active_task_turn.get()
        if turn is None:
            return {"error": "缺少活动会话"}
        tasks = await store.recent(turn[0])
        return {
            "tasks": [
                {
                    "id": task.id,
                    "state": task.state.value,
                    "prompt": task.prompt[:240],
                    "excerpt": (task.result or "")[:600],
                }
                for task in tasks[:5]
            ]
        }

    return (
        Tool(
            "delegate_task",
            "用户明确要求交给后台的文字整理或分析；立即返回任务号。",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1, "maxLength": 4000}
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            delegate,
        ),
        Tool(
            "task_status",
            "查询当前会话的后台任务，必须提供已有任务号。",
            {
                "type": "object",
                "properties": {"id": {"type": "string", "pattern": "^[a-f0-9]{32}$"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            status,
        ),
        Tool(
            "list_tasks",
            "查询当前会话最近的后台任务及结果摘录。用户问进度但没给任务号时先使用此工具，"
            "再按需用 task_status 查询详情；多个任务时结合说明确认用户指的是哪一项。",
            {"type": "object", "properties": {}, "additionalProperties": False},
            recent,
        ),
    )

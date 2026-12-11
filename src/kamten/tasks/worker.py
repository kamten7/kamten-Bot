"""从持久队列领用任务，执行受限的文本工作。"""

import asyncio
import logging

import asyncpg

from kamten.agent.tool_loop import ToolLoop
from kamten.agent.tools import builtin_tools
from kamten.application.conversation import Message, Role, new_id, utc_now
from kamten.models.client import ModelError
from kamten.models.routing import ChatProvider
from kamten.tasks.store import Task, TaskState, TaskStore

LOGGER = logging.getLogger(__name__)
LEASE_SECONDS = 8.0
HEARTBEAT_SECONDS = 1.0


class TaskExecutor:
    """按固定权限执行文本任务，并提供无需模型密钥的联调流程。"""

    def __init__(self, model: ChatProvider | None) -> None:
        """在线时只挂载字符统计和时间查询，禁止递归委托。"""
        self._loop = (
            ToolLoop(
                model,
                builtin_tools(),
                lambda: frozenset({"count_text", "current_time"}),
                max_rounds=4,
                max_calls=6,
                timeout=300,
            )
            if model is not None
            else None
        )

    async def execute(self, task: Task) -> str:
        """返回可持久保存的纯文本报告。"""
        if task.kind == "demo":
            await asyncio.sleep(task.delay)
            return f"联调任务已完成。输入共 {len(task.prompt)} 个字符。\n任务说明：{task.prompt}"
        if task.kind == "workshop" and task.delay:
            await asyncio.sleep(task.delay)
        if task.kind == "workshop" and (self._loop is None or task.delay):
            return (
                f"工坊报告\n目标 · {task.prompt}\n核对 · 已完成离线整理，等待人工检查。"
            )
        if self._loop is None:
            return f"离线整理\n说明：{task.prompt}\n字数：{len(task.prompt)}"
        instruction = Message(
            new_id(),
            Role.SYSTEM,
            (
                "围绕指定目标整理工作报告，依次给出目标、产物和可验证的核对要点。"
                if task.kind == "workshop"
                else "独立完成该文本任务并返回可交付的结果，说明不确定之处。"
            ),
            utc_now(),
        )
        request = Message(new_id(), Role.USER, task.prompt, utc_now())
        return await self._loop.respond((instruction, request))


class Worker:
    """使用有限并发和定期心跳保持任务所有权。"""

    def __init__(
        self,
        store: TaskStore,
        executor: TaskExecutor,
        *,
        concurrency: int = 2,
        heartbeat: float = HEARTBEAT_SECONDS,
        lease: float = LEASE_SECONDS,
    ) -> None:
        """设置并发数、心跳和租约周期，时间单位为秒。"""
        if not 1 <= concurrency <= 8 or not 0 < heartbeat < lease:
            raise ValueError("任务并发须在 1 到 8 之间，且租约长于心跳")
        self.store, self.executor = store, executor
        self.concurrency, self.heartbeat, self.lease = concurrency, heartbeat, lease

    async def _run_claimed(self, task: Task) -> None:
        """在时限内执行任务，每次续约失败都会停止等待旧执行。"""
        LOGGER.info(
            "任务开始 task=%s kind=%s timeout=%ss", task.id, task.kind, task.timeout
        )
        work = asyncio.create_task(self.executor.execute(task))
        try:
            async with asyncio.timeout(task.timeout):
                while True:
                    completed, _ = await asyncio.wait((work,), timeout=self.heartbeat)
                    if completed:
                        result = work.result()
                        if not result.strip():
                            raise ValueError("任务没有生成文本")
                        await self.store.finish(task, TaskState.DONE, result=result)
                        LOGGER.info("任务完成 task=%s", task.id)
                        return
                    if not await self.store.renew(task, self.lease):
                        return
        except TimeoutError:
            LOGGER.warning("任务超时 task=%s", task.id)
            await self.store.finish(task, TaskState.TIMEOUT, detail="execution_timeout")
        except ModelError as exc:
            state = (
                TaskState.TIMEOUT
                if exc.kind in {"timeout", "turn_timeout"}
                else TaskState.FAILED
            )
            LOGGER.warning("任务模型失败 task=%s kind=%s", task.id, exc.kind)
            await self.store.finish(task, state, detail=exc.kind)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            # 数据库断开时由后续恢复流程回收租约，保留原任务。
            raise
        except Exception as exc:
            LOGGER.warning(
                "后台任务失败 task=%s 类型为 %s", task.id, type(exc).__name__
            )
            await self.store.finish(task, TaskState.FAILED, detail="execution_failed")
        finally:
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    async def _slot(self) -> None:
        """持续领用任务，数据库临时不可用时保留循环。"""
        while True:
            try:
                await self.store.recover()
                task = await self.store.claim(self.lease)
                if task is not None:
                    await self._run_claimed(task)
                    continue
            except (
                asyncpg.PostgresError,
                asyncpg.InterfaceError,
                OSError,
                TimeoutError,
            ) as exc:
                LOGGER.warning("后台任务队列暂不可用，类型为 %s", type(exc).__name__)
            await asyncio.sleep(0.5)

    async def run(self) -> None:
        """启动执行槽，并在进程退出时交由租约处理未完成任务。"""
        async with asyncio.TaskGroup() as workers:
            for _ in range(self.concurrency):
                workers.create_task(self._slot())

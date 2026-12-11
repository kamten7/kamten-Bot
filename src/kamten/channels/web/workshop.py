"""提供当前 Web 会话的工坊控制、进度与产物接口。"""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from kamten.channels.web.routes import WebPanel, require_browser_write
from kamten.workshop.policy import Policy, Settings, Trigger
from kamten.workshop.runner import Runner


class WorkshopOptions(BaseModel):
    """编辑会话工坊权限及调度参数。"""

    model_config = ConfigDict(extra="forbid")

    # 显式允许工坊接受运行。
    enabled: bool
    # 临时停止调度或执行。
    paused: bool
    # 允许每日时间窗触发。
    scheduled: bool
    # 允许授权来源的事件触发。
    events: bool
    # 前台发言到达时的策略。
    policy: Policy
    # UTC 允许时段。
    start_hour: int
    end_hour: int
    # 开始两轮的最小间距。
    cooldown: int
    # 每个 UTC 日的配额。
    daily_limit: int
    # 自动触发使用的任务说明。
    prompt: str
    # 离线演示等待秒数，为零时使用当前 worker 配置。
    demo_seconds: int


class ManualRun(BaseModel):
    """用户发起一轮可重试的工坊运行。"""

    # 浏览器生成的请求编号。
    key: Annotated[str, Field(min_length=1, max_length=120)]
    # 本次独立的工作说明；省略时沿用配置。
    prompt: Annotated[str, Field(min_length=1, max_length=2000)] | None = None


def workshop_router(panel: WebPanel, runner: Runner) -> APIRouter:
    """注册仅可在当前浏览器会话操作的工坊路由。"""
    router = APIRouter(prefix="/threads/{thread_id}/workshop")
    writes = [Depends(require_browser_write)]

    async def scope_for(thread_id: str) -> str:
        """使用真实 Web 会话编号解析业务作用域。"""
        return (await panel._thread(thread_id)).scope

    @router.get("")
    async def overview(thread_id: str) -> dict:
        """返回配置、运行列表和未读结果。"""
        scope = await scope_for(thread_id)
        runs = await runner.workshop.recent(scope)
        return {
            "settings": asdict(await runner.workshop.settings(scope)),
            "runs": [
                {
                    key: value
                    for key, value in row.items()
                    if key not in {"scope", "report", "request_key"}
                }
                for row in runs
            ],
            "unread": sum(
                row["finished_at"] is not None and row["read_at"] is None
                for row in runs
            ),
        }

    @router.post("/settings", dependencies=writes)
    async def configure(thread_id: str, options: WorkshopOptions) -> dict:
        """应用本会话设置，并立即检查需要暂停或恢复的工作。"""
        scope = await scope_for(thread_id)
        settings = Settings(**options.model_dump())
        await runner.workshop.configure(scope, settings)
        await runner.step(scope)
        return asdict(settings)

    @router.post("/runs", dependencies=writes, status_code=201)
    async def start(thread_id: str, payload: ManualRun) -> dict:
        """申请一次手动运行，已处理过的请求返回原编号。"""
        scope = await scope_for(thread_id)
        run = await runner.workshop.admit(
            scope, Trigger.MANUAL, payload.key, payload.prompt
        )
        await runner.step(scope)
        return {"id": run["id"]}

    @router.post("/runs/{run_id}/cancel", dependencies=writes)
    async def cancel(thread_id: str, run_id: str) -> dict:
        """取消尚未完成的运行。"""
        if not await runner.cancel(await scope_for(thread_id), run_id):
            raise HTTPException(409, "当前会话没有可以取消的此项运行")
        return {"cancelled": True}

    @router.post("/runs/{run_id}/read", dependencies=writes)
    async def read(thread_id: str, run_id: str) -> dict:
        """确认已查看本次工坊结果。"""
        if not await runner.acknowledge(await scope_for(thread_id), run_id):
            raise HTTPException(404, "没有本会话的最终报告")
        return {"read": True}

    @router.get("/runs/{run_id}")
    async def detail(thread_id: str, run_id: str) -> dict:
        """查看运行阶段、报告以及已合并的前台消息计数。"""
        scope = await scope_for(thread_id)
        row = await runner.pool.fetchrow(
            "SELECT id,state,report,buffered,finished_at,read_at FROM kamten_workshop_runs WHERE scope=$1 AND id=$2",
            scope,
            run_id,
        )
        if row is None:
            raise HTTPException(404, "没有本会话的此项运行")
        return {**dict(row), "trace": await runner.trace(scope, run_id)}

    @router.get("/runs/{run_id}/report", response_class=PlainTextResponse)
    async def report(thread_id: str, run_id: str) -> PlainTextResponse:
        """下载已经归档的报告。"""
        row = await detail(thread_id, run_id)
        if row["state"] != "done" or not row["report"]:
            raise HTTPException(409, "工坊报告还没有生成")
        text = row["report"]
        if row["buffered"]:
            text += f"\n\n前台记录 · 归档时已合并 {row['buffered']} 条发言。"
        return PlainTextResponse(
            text, headers={"Content-Disposition": 'attachment; filename="workshop.txt"'}
        )

    return router

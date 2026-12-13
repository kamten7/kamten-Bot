# kamten-Bot

有固定性格、会记住你的陪伴型 AI 助理。

kamten-Bot 将流式对话、长期记忆、多模态交互和后台任务连接到同一套异步会话服务，提供网页工作台、QQ 和命令行入口。角色会结合本地作息、精力和关系阶段调整表达，也可以在用户授权后进入聚焦模式，执行创作或演示操作。

[快速开始](#快速开始) · [系统架构](#系统架构) · [执行流程](#执行流程) · [模块与接口](#模块与接口) · [HTTP API](#http-api) · [部署与验证](#部署与验证)

## 功能概览

| 能力 | 当前实现 |
| --- | --- |
| 多入口对话 | 网页、QQ、CLI 共用会话服务，同一会话串行处理，不同会话可独立执行 |
| 流式回复 | 网页通过 SSE 接收增量，CLI 逐段打印，支持断开取消和完整回复落库 |
| 模型与工具 | OpenAI 兼容接口、主备线路、有限重试与冷却，多轮工具调用具有轮次、次数和耗时预算 |
| 长期记忆 | PostgreSQL 保存历史、笔记与日记，关键词和 pgvector 向量双路召回，融合排名与时间衰减，Redis 缓存召回结果 |
| 角色行为 | 四种表达风格、作息精力、关系阶段，以及默认关闭的主动接话和私聊追问 |
| 图片与媒体 | 图片理解、生成及参考图编辑，QQ 附件归档、群快照、转发分页和表情素材检索 |
| 后台任务 | 独立 worker、持久队列、租约与心跳、取消和超时、结果通知及重启恢复 |
| 聚焦工作台 | 创作项目、浏览器演示、Android 演示和相机多帧输入，按模式授权并在退出或空闲到期后撤销 |
| 自主工坊 | 手动、UTC 时间窗和事件触发，前台发言协调、运行报告、GitHub 仓库事件轮询与模拟动态发布 |
| 调试与发布 | 请求编号、轮次轨迹、脱敏导出、反馈标注、健康探针、容器部署及发布验证门 |

未配置远程模型时，聊天使用固定模拟回复，图像生成提供带标识的本地预览，检索向量使用确定性词特征。真实语义向量、视觉理解和图像生成可分别接入兼容服务。QQ 空间发布目前使用模拟账号，浏览器和 Android 操作围绕项目自建演示实现。

## 快速开始

### 环境要求

| 组件 | 要求 | 使用场景 |
| --- | --- | --- |
| Python | 3.11+ | 后端、CLI、QQ、worker |
| Node.js | 20.19+ 的 20 系列，或 22.12+ | Vite 前端开发与构建 |
| PostgreSQL | 支持 pgvector 扩展，Compose 使用 PostgreSQL 16 | 历史、记忆、任务与工坊持久化 |
| Redis | Compose 使用 Redis 7.4 | 可选的召回缓存 |
| Docker Compose | 支持 `--wait` 和 profiles | 启动中间件或完整容器服务 |
| NapCat / Android SDK | 按需安装 | QQ 通道 / Android 模拟器演示 |

### 安装并体验离线对话

在项目根目录执行以下 PowerShell 命令。已激活 Conda 环境时，可从安装依赖这一步开始，所选环境的 Python 需满足版本要求。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
kamten doctor
kamten chat "你好"
kamten chat "统计字符：你好"
kamten web
```

打开 [本地工作台](http://127.0.0.1:8765/)，即可体验聊天和部分离线演示。安装完成后的离线模式无需模型密钥或网络。未配置数据库时，会话历史保存在当前进程内，重启后清空。

`kamten chat` 可进入终端交互模式。按 Ctrl+D，或在 Windows 上按 Ctrl+Z 后回车退出。所有命令也可使用 `python -m kamten` 调用，例如 `python -m kamten web`。

### 前后端分别启动

后端在项目根目录启动，默认端口为 `8766`。

```powershell
python -m kamten api
```

在第二个终端启动前端。

```powershell
cd frontend
npm ci
npm run dev
```

打开 [前端工作台](http://127.0.0.1:5176/)。Vite 将 `/api` 转发到后端，并保留 Host 和 Origin 供后端校验。接口文档位于 [Swagger UI](http://127.0.0.1:8766/docs)。`npm run build` 的前端构建产物写入 `frontend/dist/`。

### 启用持久化与后台任务

复制配置模板，根据实际环境填写本地 `kamten.toml`。

```powershell
Copy-Item kamten.example.toml kamten.toml
```

通用配置支持以下字段，连接地址中的占位值需替换为自己的配置。

```toml
session = "local"
log_level = "INFO"
database_url = "postgresql://<user>:<password>@<host>:<port>/<database>"
redis_url = "redis://:<password>@<host>:<port>/0"
```

如使用仓库的 Compose，在本地 `.env` 中设置 `KAMTEN_POSTGRES_PASSWORD`、`KAMTEN_POSTGRES_PORT`、`KAMTEN_REDIS_PASSWORD` 和 `KAMTEN_REDIS_PORT`，再启动中间件。应用连接配置需与之匹配。

```powershell
docker compose up -d --wait
kamten --config kamten.toml doctor --storage
kamten --config kamten.toml api
```

在另一个已激活同一 Python 环境的终端运行 worker。

```powershell
kamten --config kamten.toml worker --concurrency 2
```

网页左侧的「任务」可提交工作、查看状态和下载报告。「工坊」中启用工坊后，可启动手动运行或配置调度。首次联调可使用界面中的离线演示任务。

## 工作台与使用场景

| 入口 | 可以做什么 | 依赖 |
| --- | --- | --- |
| 对话 | 新建会话、流式聊天、上传图片、查看参考记忆与角色精力 | 远程模型可选 |
| 记忆 | 保存笔记、查看日记和检索长期记忆 | PostgreSQL |
| 任务 | 提交、查询、取消任务，查看状态记录并确认结果通知 | PostgreSQL 与 worker |
| 聚焦 | 创建创作项目、上传角色参考图、生成作品、操作演示控件和回放宏 | 按模式启用存储、图像服务或 Android SDK |
| 相机与视频帧 | 主动授权相机或选择本地媒体，上传两到三帧并查看差异摘要 | 浏览器采集授权与相机聚焦模式 |
| 工坊 | 设置工作目标、时间窗、配额和前台策略，查看运行阶段与报告 | PostgreSQL 与 worker |
| 调试 | 查看轮次、工具状态、模型用量和错误，导出脱敏样本并标注反馈 | 内存轨迹或 PostgreSQL |

## 系统架构

后端使用 FastAPI / Uvicorn，前端使用原生 JavaScript / CSS 和 Vite。渠道层负责协议转换，应用层协调会话，模型、记忆、角色和任务通过独立模块组合。持久任务由单独进程执行。

```mermaid
flowchart TB
    subgraph Entry[交互入口]
        UI[网页工作台 · Vite]
        QQ[QQ · OneBot 11]
        CLI[CLI]
    end
    subgraph App[后端应用]
        API[FastAPI · REST 与 SSE]
        Conversation[Conversation · 会话协调]
        Persona[角色 · 精力 · 关系]
        Memory[长期记忆 · 双路检索]
        Agent[ToolLoop · 工具注册与执行预算]
        Models[模型路由 · 主备与流式输出]
        Focus[聚焦模式 · 授权与适配器]
        Workshop[工坊 · 调度与事件]
        Tasks[任务队列 · 状态与通知]
        Trace[轮次轨迹 · 脱敏导出]
    end
    UI --> API
    API --> Conversation
    QQ --> Conversation
    CLI --> Conversation
    Conversation --> Persona
    Conversation --> Memory
    Conversation --> Agent
    Conversation --> Trace
    Agent --> Models
    Agent --> Tasks
    Agent --> Focus
    API --> Focus
    API --> Workshop
    API --> Tasks
    Workshop --> Tasks
    Tasks <--> Worker[独立 worker]
    Worker --> Models
    Models --> Provider[兼容模型服务]
    Memory --> PG[(PostgreSQL · pgvector)]
    Memory --> Redis[(Redis 缓存)]
    Tasks --> PG
    Workshop --> PG
    Trace --> PG
    Conversation --> PG
    Focus --> Media[本地媒体与创作项目]
```

### 会话与记忆的归属

消息、任务和工坊运行属于会话，笔记、长期记忆、精力和关系属于主体。映射规则由 `identity.subject_for(scope)` 统一提供。

| 入口 | 会话范围 | 记忆主体 |
| --- | --- | --- |
| 网页 | `web:<thread_id>` | `owner`，本机多个对话共享 |
| 命令行 | CLI 传入的会话标识 | `owner`，与本机网页共享 |
| QQ 私聊 | `qq:<bot>:private:<user>` | 与该会话范围相同 |
| QQ 群聊 | `qq:<bot>:group:<group>` | 与该群范围相同 |

配置持久化后，网页新建会话会拥有独立消息历史，同时仍能召回本机主人的记忆。QQ 私聊和群聊分别保留各自的记忆主体。

## 执行流程

### 一轮流式对话

```mermaid
sequenceDiagram
    actor User as 用户
    participant Web as 网页
    participant API as FastAPI
    participant Conv as Conversation
    participant Memory as 记忆与角色
    participant Loop as ToolLoop
    participant LLM as 模型服务
    participant Store as 历史存储
    User->>Web: 发送文字或图片
    Web->>API: POST messages/stream
    API->>API: 校验会话、输入与请求编号
    API->>Conv: reply(incoming, on_delta)
    Conv->>Store: 读取当前会话历史
    Conv->>Memory: 召回主体记忆并生成角色提示
    Conv->>Loop: 提交本轮上下文
    loop 在时间、轮次与调用数预算内
        Loop->>LLM: 请求回复与工具调用
        LLM-->>Loop: 正文增量或工具调用
        opt 模型请求工具
            Loop->>Loop: 校验权限和参数、执行并回传结果
        end
        Loop-->>Web: 经应用与 API 回传 SSE delta
    end
    Loop-->>Conv: 最终回复
    Conv->>Store: 一并追加用户消息和完整回复
    Conv->>Memory: 更新角色状态并维护记忆
    API-->>Web: SSE done，携带完整响应
```

同一 `Conversation` 实例内，同一会话从读取历史到追加回复持有会话锁。生成失败或流式生成期间连接断开时取消未完成的工作。模型忽略流式参数、返回普通 JSON 时，兼容客户端也能按相同事件格式处理。

### 长期记忆召回

```mermaid
flowchart LR
    Q[当前消息与主体] --> Cache{版本化缓存命中?}
    Cache -->|命中| IDs[候选编号与评分]
    Cache -->|未命中| K[关键词召回]
    Cache -->|未命中| V[向量召回]
    K --> Rank[排名融合与时间衰减]
    V --> Rank
    V -->|服务失败| K
    Rank --> IDs
    IDs --> Fetch[按主体从数据库读取正文]
    Fetch --> Check{记忆版本仍一致?}
    Check -->|是| Context[本轮参考记忆]
    Check -->|否| Drop[放弃本次召回结果]
```

缓存保存候选编号与评分，正文从 PostgreSQL 读取。记忆增删会改变版本，读取后再次核对版本，避免旧候选进入新一轮上下文。远程 embedding 未配置时，使用离线词特征向量建立检索基线。

### 后台任务生命周期

```mermaid
stateDiagram-v2
    [*] --> queued: 提交任务
    queued --> running: 原子领用并签发租约
    queued --> cancelled: 用户取消
    running --> done: 完成并保存结果
    running --> failed: 执行失败
    running --> timeout: 超过执行时限
    running --> cancelled: 用户取消
    running --> queued: 租约过期且仍有重试预算
    running --> interrupted: 租约过期且预算耗尽
    done --> [*]
    failed --> [*]
    timeout --> [*]
    cancelled --> [*]
    interrupted --> [*]
```

队列通过 PostgreSQL `FOR UPDATE SKIP LOCKED` 原子领用，worker 定期续约，写入结果时校验当前租约。任务状态、执行事件和通知状态持久保存，前端可查询结果并确认已读。

## 模块与接口

以下为主要 Python 接口。标注为异步的方法需使用 `await`，实现位置可直接跳转源码。

| 模块 | 主要接口 | 职责与约定 |
| --- | --- | --- |
| [application](src/kamten/application/conversation.py) | `Conversation.reply(incoming, *, on_delta=None)` | 异步返回 `Reply`，通过可选回调下发增量，协调历史、记忆与角色 |
| [bootstrap](src/kamten/application/bootstrap.py) | `build_conversation(model, *, max_rounds, timeout, ...)` | 为渠道组装会话服务，支持注入存储、记忆、任务和轨迹实现 |
| [agent](src/kamten/agent/tool_loop.py) | `ToolLoop.respond(messages)` / `stream(messages)` | 分别返回完整文本或异步文本流，控制执行预算 |
| [tools](src/kamten/agent/tools.py) | `ToolRegistry.describe(allowed)` / `execute(call, allowed)` | 生成当前工具描述，异步校验并执行工具，返回 `ToolResult` |
| [models](src/kamten/models/routing.py) | `ChatProvider.complete(messages, tools)` / `stream(messages, tools)` | 统一完整响应与异步模型事件流，`RoutedModel` 提供主备线路选择 |
| [memory](src/kamten/memory/journal.py) | `JournalMemory.prepare(scope, subject, text)` / `after_reply(scope, subject)` | 异步准备本轮记忆上下文，回复后维护日记 |
| [search](src/kamten/memory/search.py) | `MemorySearch.search(subject, text)` | 异步返回包含原始记忆和两路排名的有序 `SearchHit` 元组 |
| [identity](src/kamten/identity/person.py) | `subject_for(scope)` | 将渠道会话映射为稳定记忆主体 |
| [persona](src/kamten/persona/energy.py) | `Persona.hint(subject)` / `replied(subject, proactive)` | 异步生成角色提示并更新精力，结合关系阶段调整表达 |
| [storage](src/kamten/storage/postgres.py) | `open_postgres(url)` / `PostgresStore.load()` / `append()` | 异步管理连接、自动迁移及会话历史，可替换为进程内 `MemoryStore` |
| [tasks](src/kamten/tasks/store.py) | `TaskStore.submit()` / `get()` / `cancel()` / `claim()` | 异步持久化任务和状态，供 Web、CLI、QQ 与 worker 共用 |
| [worker](src/kamten/tasks/worker.py) | `Worker.run()` / `TaskExecutor.execute(task)` | 异步执行受限文本任务，维护并发槽、心跳和租约 |
| [focus](src/kamten/focus/modes.py) | `Focus.enter(scope, mode)` / `require()` / `exit()` | 同步签发、校验和撤销聚焦授权，按模式限制可用工具 |
| [media](src/kamten/media/jobs.py) | `Vision.prepare(text, pictures)` / `ImageJobs.run(...)` | 异步准备图片上下文并管理生成、编辑作业 |
| [workshop](src/kamten/workshop/runner.py) | `Workshop.admit()` / `Runner.step(scope)` / `tick()` | 异步受理手动或自动触发，将工坊运行交给任务队列并归档报告 |
| [observability](src/kamten/observability/trace.py) | `TraceRecorder.record(event)` | 异步记录阶段、状态、耗时与模型用量，支持内存或 PostgreSQL 实现 |
| [release](src/kamten/release/gate.py) | `ReleaseGate(project).run()` | 同步运行检查并返回 `GateReport`，保存逐步骤输出和汇总 |

前端位于 [frontend/kamten_ui](frontend/kamten_ui)，HTTP 适配器位于 [channels/web](src/kamten/channels/web)，QQ 的协议、连接、排队与发送逻辑位于 [channels/qq](src/kamten/channels/qq)。

## HTTP API

后端提供 [OpenAPI JSON](http://127.0.0.1:8766/openapi.json) 和 [Swagger UI](http://127.0.0.1:8766/docs)。以下路径以独立 API 默认端口为例，单进程 `web` 模式使用 `8765`。

- 写接口携带 `X-Kamten-Request: 1`，Swagger UI 中也需填写该请求头。
- 服务校验本机 Host 与同源 Origin，前端开发通过 Vite 的 `/api` 代理访问。
- 聚焦适配器使用 `X-Kamten-Focus` 授权编号，多帧输入额外使用 `X-Kamten-Capture`。
- 常规错误返回 `{"error": "提示文字"}`，常见状态包括 `400`、`403`、`404`、`409`、`413`、`502` 和 `503`。流式接口开始输出后的错误通过 SSE `error` 事件返回。
- 响应头 `X-Request-Id` 可用于关联后端日志。

### 聊天、记忆、图片与任务

下表中 `T` 代表 `/api/threads/{thread_id}`。

| 方法 | 路径 | 输入与结果 |
| --- | --- | --- |
| GET | `/api/state` | 返回在线模式、持久化和功能启用状态 |
| GET / POST | `/api/threads` | 列出会话 / 创建会话，创建返回 `201` 和新会话对象 |
| GET | `T` | 返回 `thread`、`messages`、`energy` |
| POST | `T/messages` | 表单 `text`、可选 `images` 和 `request_key`，返回完整回复 |
| POST | `T/messages/stream` | 与普通发送接口相同输入，返回 SSE |
| GET / POST | `T/memory` | 用查询参数 `q` 检索或列出记忆 / 用表单 `text` 保存笔记 |
| POST | `T/images` | 表单 `text` 与可选 `reference` 图片，成功返回图片 `url` |
| GET | `T/images/{job_id}` | 读取该会话已完成的图片 |
| GET / POST | `T/tasks` | 列出任务 / 用表单 `text`、可选 `demo_seconds`、`request_key` 提交任务 |
| GET | `T/tasks/{task_id}` | 返回任务状态、结果与事件记录 |
| POST | `T/tasks/{task_id}/cancel` | 取消排队或运行中的任务 |
| GET | `T/task-notices` | 查询待查看的任务结果 |
| POST | `T/task-notices/{task_id}/ack` | 确认已查看任务结果 |

图片上传使用 `multipart/form-data`，每轮聊天最多三张图片。普通发送与流式发送返回的完整结果均包含 `thread`、`reply`、`references` 和 `energy`。配置持久化工坊服务后，`request_key` 用于前台请求去重和重试结果复用。

在 PowerShell 中创建会话并发送一条消息。

```powershell
$base = "http://127.0.0.1:8766"
$headers = @{ "X-Kamten-Request" = "1" }
$thread = Invoke-RestMethod -Method Post -Uri "$base/api/threads" -Headers $headers
Invoke-RestMethod -Method Post -Uri "$base/api/threads/$($thread.id)/messages" -Headers $headers -Body @{ text = "你好"; request_key = "example-turn-1" }
```

### 流式事件

网页通过 `fetch` 发起 POST 并读取 `text/event-stream` 响应。

| 事件 | 数据 | 含义 |
| --- | --- | --- |
| `delta` | `{"text": "..."}` | 新产生的正文片段 |
| `done` | 完整聊天响应对象 | 本轮结束，更新会话、记忆引用和精力 |
| `error` | `{"error": "..."}` | 本轮未完成，显示失败提示 |

等待增量期间每十秒可发送一行 `: ping` 注释心跳。工具轮次中的说明也会下发，历史保存最终一轮的完整正文。

```powershell
curl.exe -N -H "X-Kamten-Request: 1" -F "text=你好" "$base/api/threads/$($thread.id)/messages/stream"
```

### 聚焦、工坊与调试

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET / POST | `T/focus` | 查询状态 / JSON `{"mode":"creative"}` 进入模式，返回授权信息 |
| POST | `T/focus/exit` | JSON `{"token":"<focus-token>"}` 退出 |
| GET / POST | `T/focus/projects` | 列出 / 新建创作项目 |
| GET | `T/focus/projects/prompt` | 获取当前会话提示词 |
| GET | `T/focus/projects/{project_id}` | 项目详情 |
| POST | `T/focus/projects/{project_id}/assets` | 上传参考素材 |
| POST | `T/focus/projects/{project_id}/render` | 提交图像创作 |
| GET | `T/focus/demo`、`T/focus/demo/screenshot` | 演示控件状态 / 快照 |
| POST | `T/focus/demo/connect`、`T/focus/demo/action`、`T/focus/demo/replay` | 连接 Android 演示 / 执行动作 / 回放宏 |
| POST | `T/focus/frames/consent`、`T/focus/frames` | 授权或撤销采集 / 上传两到三帧 |
| GET | `T/workshop` | 查看设置、运行列表与未读结果 |
| POST | `T/workshop/settings`、`T/workshop/runs` | JSON 更新调度参数 / 发起运行 |
| GET | `T/workshop/runs/{run_id}`、`T/workshop/runs/{run_id}/report` | 查看阶段轨迹 / 下载纯文本报告 |
| POST | `T/workshop/runs/{run_id}/cancel`、`T/workshop/runs/{run_id}/read` | 取消运行 / 确认已读 |
| GET | `T/workshop/social` | 仓库监控、事件与模拟发布状态 |
| POST | `T/workshop/social/watch`、`T/workshop/social/watch/remove` | 开启 / 停止授权仓库轮询 |
| POST | `T/workshop/social/fixtures/{source}`、`T/workshop/social/events/read` | 重放固定事件 / 确认事件已读 |
| POST | `T/workshop/social/drafts` | 保存模拟发布预览 |
| POST | `T/workshop/social/publications/{key}/{action}` | 确认、重试或取消模拟发布 |
| GET | `/api/debug/summary`、`/api/debug/threads/{thread_id}` | 调试概览 / 会话轨迹与状态 |
| GET | `/api/debug/threads/{thread_id}/export` | 导出脱敏样本 |
| POST | `/api/debug/feedback` | JSON 提交反馈标注 |
| GET | `/livez`、`/healthz` | 进程存活 / 已配置依赖就绪检查 |

聚焦模式包括 `creative`、`browser`、`android` 和 `camera`。工坊与社交路由在配置 PostgreSQL 后注册，字段约束和各适配器的请求格式见运行中的 OpenAPI 文档。

## 配置与扩展入口

`--config` 显式指定 TOML 文件，环境变量逐项覆盖文件值。通用文件字段为 `session`、`log_level`、`database_url`、`redis_url` 和 `[model]`，其他专项能力通过环境变量配置。

```toml
[model]
name = "<model-name>"
base_url = "https://example.invalid/v1"
api_key = "<api-key>"
```

| 配置组 | 环境变量 | 说明 |
| --- | --- | --- |
| 会话与存储 | `KAMTEN_SESSION`、`KAMTEN_DATABASE_URL`、`KAMTEN_REDIS_URL` | 默认会话、PostgreSQL 与可选 Redis |
| 主备模型 | `KAMTEN_MODEL`、`KAMTEN_BASE_URL`、`KAMTEN_API_KEY`，备用使用 `KAMTEN_FALLBACK_` 前缀 | 接入兼容模型，完整备用键名如 `KAMTEN_FALLBACK_MODEL` |
| 请求策略 | `KAMTEN_MODEL_TIMEOUT`、`KAMTEN_MODEL_RETRIES`、`KAMTEN_MODEL_COOLDOWN` | 单次模型请求超时、有限重试及线路冷却 |
| 语义向量 | `KAMTEN_EMBED_MODEL`、`KAMTEN_EMBED_BASE_URL`、`KAMTEN_EMBED_API_KEY` | 独立 embedding 服务 |
| 图片理解 | `KAMTEN_NATIVE_VISION`、`KAMTEN_FALLBACK_NATIVE_VISION`，或 `KAMTEN_VISION_MODEL`、`KAMTEN_VISION_BASE_URL`、`KAMTEN_VISION_API_KEY` | 主备模型原生视觉，或独立视觉描述模型 |
| 图片生成 | `KAMTEN_IMAGE_MODEL`、`KAMTEN_IMAGE_BASE_URL`、`KAMTEN_IMAGE_API_KEY` | 图像生成与参考图编辑服务 |
| 角色行为 | `KAMTEN_PERSONA_NAME`、`KAMTEN_PERSONA_STYLE`、`KAMTEN_PROACTIVE`、`KAMTEN_FOLLOWUP_SECONDS` | 风格为 `companion`、`consultant`、`crisp`、`warm`，默认陪伴风格 |
| 聚焦与媒体 | `KAMTEN_FOCUS_IDLE_SECONDS`、`KAMTEN_MEDIA_ROOT` | 聚焦空闲期限与媒体存储位置 |
| Android | `KAMTEN_FOCUS_ADB`、`KAMTEN_FOCUS_EMULATOR` | ADB 路径与用户指定的模拟器编号 |
| GitHub 事件 | `KAMTEN_GITHUB_REPOS`、`KAMTEN_GITHUB_TOKEN` | 逗号分隔的授权仓库清单与可选鉴权 |
| 日志与轨迹 | `KAMTEN_LOG_LEVEL`、`KAMTEN_LOG_DIR`、`KAMTEN_LOG_FILE`、`KAMTEN_LOG_COLOR`、`KAMTEN_TRACE_RETENTION_DAYS`、`KAMTEN_DEBUG_EXPORT` | 日志输出、轨迹保留与导出开关 |

`doctor` 检查配置格式，`doctor --storage` 实际检查数据库和缓存。模型连接及鉴权可通过一轮聊天验证。在线模型、视觉、图像和向量服务分别配置，API 与 worker 应使用一致的本地配置。

### 角色风格与关系

角色提示由 [persona/prompt.py](src/kamten/persona/prompt.py) 统一生成，组织身份、职责、边界、语气和关系信息。通过 `KAMTEN_PERSONA_STYLE` 选择表达风格。

| 风格 | 表达特点 |
| --- | --- |
| `companion`，默认 | 日常陪伴，口语短句，先回应情绪再讨论事情 |
| `consultant` | 技术分析，先给结论和依据，再说明方案取舍 |
| `crisp` | 简洁执行，优先说明动作与下一步 |
| `warm` | 温和交流，适合日常聊天与群聊 |

关系阶段结合已保存记忆和认识天数推算。记忆少于三条时为 `new`，逐步熟悉后为 `familiar`，记忆至少十条且认识满七天后为 `close`。关系和精力参与表达提示，主动接话与追问分别由 `KAMTEN_PROACTIVE` 和 `KAMTEN_FOLLOWUP_SECONDS` 显式开启。

### QQ 通道

在 NapCat 启用 OneBot 11 正向 WebSocket，设置 `KAMTEN_QQ_URL`、`KAMTEN_QQ_SELF_ID` 和服务所需的 `KAMTEN_QQ_TOKEN`。用 `KAMTEN_QQ_USERS`、`KAMTEN_QQ_GROUPS` 或 `KAMTEN_QQ_ADMINS` 配置至少一种白名单，多个 ID 以逗号分隔，远程连接使用 WSS。

```powershell
kamten doctor --qq
kamten qq
```

私聊即时入队，群聊合并短时间内的消息，被提及时接话。队列处理重复事件和迟到重放，发送侧区分明确未发送与结果未知。

| 场景 | 命令 |
| --- | --- |
| 管理员私聊 | `/status`、`/pause`、`/resume`、`/model`、`/poke` |
| 后台任务 | `/task submit 内容`、`/task list`、`/task status 任务号`、`/task cancel 任务号` |
| 群快照与转发 | `/snapshot`、`/snapshots 关键词`、回复转发后发送 `/forward 页码` |
| 素材与创作 | `/sticker 关键词`、管理员私聊 `/draw 提示词` |
| 共享目录文件 | 管理员私聊 `/send 相对路径`，需配置 `KAMTEN_QQ_FILE_ROOT` |

`KAMTEN_QQ_MEDIA_ROOT` 指定允许读取的 NapCat 共享媒体目录，`KAMTEN_MEDIA_ROOT` 用于归档附件和群快照。

### 聚焦与自主工坊

进入聚焦模式时签发本次授权编号，默认空闲 120 秒后到期。创作项目可保存并恢复，浏览器和 Android 演示支持「标记 → 确认 → 保存宏 → 复位 → 回放」，每步核对前后状态。连接真实 Android 模拟器前，可运行 [android-demo/build.ps1](android-demo/build.ps1) 构建自建演示应用，通过 ADB 安装后配置设备入口。

工坊按 UTC 时间窗调度，时间窗首尾相同表示全天。前台发言策略可选择暂停工坊并在回复后继续，或继续工作并合并发言记录。GitHub 事件只轮询本地授权清单中的仓库，QQ 空间模拟发布经过草稿预览和显式确认。

### 常用 CLI

```powershell
kamten chat "这张图讲了什么？" --image input.jpg
kamten media generate "暖色海报" --output preview.jpg
kamten media generate "调整成暖色" --reference input.jpg --output edited.jpg
kamten memory note "我更喜欢简短的回答"
kamten memory search "回答风格"
kamten task list
```

记忆命令需要配置 PostgreSQL，可统一在 `kamten` 后加入 `--config kamten.toml`。`memory forget --yes` 会删除当前会话历史，并清空该主体的长期记忆。任务命令还包括 `submit`、`status`、`result`、`cancel`、`inbox` 和 `ack`，参数可通过各子命令的 `--help` 查询。

`chat`、`api`、`web` 和 `qq` 均可用 `--max-rounds` 和 `--turn-timeout` 设置工具轮次与会话总耗时，默认分别为四轮和三十秒。表情素材可通过 `kamten media sticker-import 图片 标签` 导入。

## 部署与验证

### 容器部署

完成前述本地 `.env` 配置后，启用 `app` profile 可构建镜像并启动网页服务、worker、PostgreSQL 和 Redis。

```powershell
docker compose --profile app up -d --build --wait
docker compose logs -f api worker
```

默认网页入口为 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)，可用 `KAMTEN_API_PORT` 调整宿主端口。PostgreSQL、Redis 和媒体分别使用持久卷。数据库迁移在应用启动时自动执行，并通过数据库锁协调多进程。

`/livez` 检查进程响应，`/healthz` 检查已配置的数据库和缓存。Compose 的发布端口绑定本机回环地址，Web 应用校验本机 Host 和同源 Origin。

### 日志与调试

默认 INFO 日志同时输出到终端和 `logs/kamten-<命令>.log`，单文件最大 10 MB，滚动保留 5 份历史文件。设置 `KAMTEN_LOG_FILE=off` 可关闭文件日志。HTTP 日志包含方法、路径、状态、耗时和请求编号，对话日志记录轮次与工具状态。

调试工作台提供阶段轨迹、模型用量、错误和脱敏导出。启用 PostgreSQL 时保存到 `kamten_turn_trace`，默认保留七天，通过 `KAMTEN_TRACE_RETENTION_DAYS` 调整。

### 测试与发布检查

```powershell
python -m pip install -e ".[test]" ruff==0.11.13
ruff check .
ruff format --check .
python -m unittest discover -s tests -v
kamten release gate
```

测试覆盖模型协议、工具循环、并发会话、QQ 排队与投递、记忆、媒体、流式输出、任务恢复、聚焦授权、工坊和部署。数据库集成用例按测试环境配置执行，CI 在 Python 3.11、3.12 和 3.13 上运行离线测试及命令验证。

发布验证门依次执行 Ruff 检查、格式检查、unittest、配置干启动和 HTTP 就绪探针，以退出码和测试收集结果判定。逐步骤输出和 `summary.json` 写入 `build/release-gate/`。`kamten release demo` 还可在临时示例项目中演示候选清单摘要、人工批准、测试验证及回滚核对。

## 常见问题

**没有模型密钥能运行吗？** 安装依赖后可以启动离线对话与网页演示，回复由模拟模型生成。启用持久任务和工坊仍需 PostgreSQL 与 worker。

**为什么换会话后还能记住我？** 本机网页与 CLI 映射到 `owner`，共享持久记忆和角色状态，各会话仍有独立历史。跨重启保留这些数据需要配置 PostgreSQL。

**为什么任务一直排队？** 检查独立 worker 是否运行，以及它与 API 是否连接同一个数据库。可从任务详情和 `logs/kamten-worker.log` 核对状态。

**为什么接口返回 403？** 核对本机 Host、Origin 与写请求的 `X-Kamten-Request: 1`。开发网页通过 Vite 代理访问 `/api`，聚焦操作还需当前有效的模式授权。

**为什么图片只有格式与尺寸信息？** 启用主备模型的原生视觉能力，或配置独立视觉描述模型。图像生成、图片理解和 embedding 服务使用各自的配置组。

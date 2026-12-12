# kamten-Bot

kamten-Bot 是一个有固定性格、会记住你的陪伴型 AI 助理。项目围绕随作息变化的精力、结合语义与关键词的双池长效记忆，以及多模态视觉感知展开。

支持离线会话，也可以连接 OpenAI 兼容模型。离线会话使用固定的模拟回复。

## 本地运行

需要 Python 3.11+。先在虚拟环境中运行 `python -m pip install .`，再执行以下命令。

    kamten doctor
    kamten chat "你好"
    kamten chat "统计字符：你好"
    kamten chat
    python -m pip install -e ".[test]"
    python -m unittest discover -s tests -v

交互模式按 Ctrl+D（Windows 上为 Ctrl+Z 后回车）退出。会话历史保存在当前进程内。离线启动后无需模型密钥或网络。

## 日志

启动后同时在终端和 `logs/` 目录留下日志，默认级别为 INFO。

- `logs/kamten-api.log`：`api` 命令启动的独立后端。
- `logs/kamten-web.log`：`web` 命令启动的单进程网页。
- `logs/kamten-worker.log`：后台 worker。
- `logs/kamten-qq.log`：QQ 通道。
- `logs/kamten-chat.log`：命令行对话；其他一次性命令同理。

每个文件最大 10 MB，滚动保留 5 份历史文件。`api`、`web`、`worker`、`qq` 的日志写到标准输出，PyCharm 里显示为普通文本；聊天命令写到标准错误，避免和回复正文混在一起。

常用开关：

    KAMTEN_LOG_LEVEL=DEBUG          # 查看更细的执行步骤
    KAMTEN_LOG_DIR=D:\logs\kamten   # 改日志目录
    KAMTEN_LOG_FILE=off             # 只输出到终端
    KAMTEN_LOG_COLOR=1              # 强制给级别文字加颜色

`kamten.toml` 的 `log_level` 或环境变量 `KAMTEN_LOG_LEVEL` 都可以设置级别。HTTP 请求日志包含方法、路径、状态码、耗时和请求编号，响应头 `X-Request-Id` 使用同一个编号。每轮对话会记录开始、结束、模型轮次、工具结果和耗时，不记录对话正文。

`/api/debug` 面板展示另一类结构化轨迹：每轮会话的阶段、工具、模型用量和错误，默认写入 PostgreSQL 的 `kamten_turn_trace` 表并保留 7 天（`KAMTEN_TRACE_RETENTION_DAYS`）。容器部署时用 `docker compose logs -f api worker` 查看标准输出。

## 前后端联调

后端用 FastAPI 和 Uvicorn，在项目根目录启动，默认监听本机 8766 端口。打开 Docker Desktop 后执行以下命令。

    docker compose up -d --wait
    python -m kamten --config kamten.toml api

后端启动后可访问 http://127.0.0.1:8766/docs 查看接口。使用 Swagger UI 发送写请求时，在请求头字段 X-Kamten-Request 填 1。

也可以在 PyCharm 直接运行 `src/kamten/__main__.py`，使用根目录的本地配置启动后端。只体验离线聊天时可执行 `python -m kamten api`。

前端需要 Node.js 20.19+（20 系列）或 22.12+。在第二个终端从项目根目录执行以下命令。

    cd frontend
    npm ci
    npm run dev

浏览器打开 `http://127.0.0.1:5176/`。前端会把 `/api` 请求转发给本机后端。首次安装依赖后，日常运行 `npm run dev` 即可。

如需单进程运行网页，可执行 `python -m kamten --config kamten.toml web`，再打开 `http://127.0.0.1:8765/`。

## 流式回复

网页和命令行都按打字机方式显示回复。网页使用 `POST /api/threads/{编号}/messages/stream`，返回 `text/event-stream`，事件类型如下。

| 事件 | 数据 | 含义 |
| --- | --- | --- |
| `delta` | `{"text": "..."}` | 模型刚产出的一段正文 |
| `done` | 与普通发送接口相同的完整响应 | 本轮结束，前端据此更新标题、参考记忆和精力 |
| `error` | `{"error": "..."}` | 本轮失败，提示文字与普通接口一致 |

首字到达前每十秒发送一行 `: ping` 注释帧，避免反向代理把空闲连接判定为超时。连接断开时服务端会取消尚未完成的一轮，历史里不会留下半条回复。工具轮次里模型写在前面的说明也会下发，界面因此能看到「先解释再动手」的过程；最终写入历史的只有最后一轮正文。

用 curl 观察事件流（`-N` 关闭缓冲）：

    curl -N -H "X-Kamten-Request: 1" -F "text=你好" \
      http://127.0.0.1:8766/api/threads/会话编号/messages/stream

`POST /api/threads/{编号}/messages` 仍然保留，返回一次性 JSON，供脚本和旧前端使用。两个接口共用同一套幂等键、记忆召回和落库逻辑。模型服务忽略 `stream` 参数、直接返回整段 JSON 时，客户端会把响应包装成一行事件后按同样格式解析，不会为此多发一次请求；命令行 `kamten chat` 也逐段打印，最终输出与整段回复一致。

## 受控变更演示

    kamten release demo

命令在临时目录复制内置示例项目，生成正常和失败两份候选补丁，输出变更清单的 SHA-256。人工用清单摘要批准后，在隔离副本里运行单元测试，再回滚到基线并核对文件哈希。两个工作区的 `audit.json` 记录了清单、批准、验证命令、退出码、输出摘要和回滚结果。验证通过只表示候选可以进入发布；本命令不会改动当前项目。

## 发布验证门

    kamten release gate

依次运行 Ruff 检查、格式检查、完整 unittest、`doctor` 干启动和 HTTP `/healthz` 探针，以真实退出码判定。测试没有收集到用例、超时、非零退出、配置错误或探针被禁用都会拒绝通过。每次运行的完整输出和 `summary.json` 保存在 `build/release-gate/<时间>/`，失败时可直接查看对应步骤的制品。

## 容器部署

默认的 `docker compose up -d --wait` 仍只启动 PostgreSQL 和 Redis，方便本机开发。完整服务使用 `app` 配置：

    docker compose --profile app up -d --build --wait

该命令构建同一个镜像并启动网页 API（http://127.0.0.1:8765/）与独立 worker。数据库和 Redis 数据保存在 `kamten-bot_postgres-data`、`kamten-bot_redis-data` 卷，媒体保存在 `kamten-bot_media-data`。模型、GitHub 等可选配置从本地 `.env` 读取，未填写时使用离线模式。

健康检查：

    curl -fsS http://127.0.0.1:8765/healthz
    curl -fsS http://127.0.0.1:8765/livez

`/healthz` 检查数据库和缓存，`/livez` 只检查进程。容器内使用 `KAMTEN_HOST=0.0.0.0`，端口仍只映射到本机回环地址。数据库迁移在 API 和 worker 启动时自动执行，多个进程通过数据库锁串行应用。

备份与恢复建议在维护窗口停止写入：

    docker compose exec -T postgres pg_dump -U kamten kamten > kamten-backup.sql
    docker compose exec -T postgres psql -U kamten kamten < kamten-backup.sql

回滚时保留当前镜像为 `kamten-bot:previous`，检出上一个已验证的提交并重新构建：

    docker tag kamten-bot:local kamten-bot:previous
    git checkout <上一个已验证提交>
    docker compose --profile app up -d --build --wait

## 聚焦工作台

启动前后端后，在左侧打开「聚焦」。选择一个模式并点「进入」。

- 创作项目可新建、恢复项目、带入当前会话最近一条用户消息、上传角色参考图和生成作品。
- 浏览器演示和 Android 离线演示可按「标记条目 → 确认标记 → 保存宏 → 复位 → 回放宏」操作，也可查看快照。
- 相机与视频帧需要用户主动开启相机，或手动选择两到三张测试图片或一段本地视频。退出模式会撤销本次授权并结束相机预览。
- 聚焦页会显示剩余时间、当前工具和退出摘要。默认空闲 120 秒，可在启动后端的终端设置 KAMTEN_FOCUS_IDLE_SECONDS 缩短联调等待。

Android 模式默认可直接运行离线控件。若要接入本机 Android 模拟器，在 Android Studio 启动一个模拟器，从项目根目录执行下面的 PowerShell 命令。若 SDK 不在默认目录，可为构建脚本传入 -Sdk 路径，并设置对应的 adb 路径。

    .\android-demo\build.ps1
    $adb = Join-Path $env:USERPROFILE 'AppData/Local/Android/Sdk/platform-tools/adb.exe'
    & $adb devices
    & $adb -s emulator-5554 install -r .\android-demo\build\kamten-focus-demo.apk
    $env:KAMTEN_FOCUS_ADB = $adb
    $env:KAMTEN_FOCUS_EMULATOR = 'emulator-5554'
    python -m kamten --config kamten.toml api

进入「Android 演示」后点「连接本机模拟器」。设备编号以 adb devices 的输出为准。若用 PyCharm 启动后端，将上述两个环境变量填到后端运行配置。

## 后台任务

后台任务使用同一 PostgreSQL，并由单独进程执行。先用本地存储配置启动执行器，再打开网页提交任务。

    kamten --config kamten.toml worker --concurrency 2

按上面的方式启动前后端，再在网页左侧打开「任务」。首次联调保留「使用 8 秒联调任务」勾选。提交后可切回对话，稍后查看状态记录和下载文本报告。命令行可用 `task submit`、`task list`、`task status`、`task result`、`task cancel` 和 `task inbox`。已查看的通知可用 `task ack` 确认。

QQ 白名单会话可用 `/task submit 内容`、`/task list`、`/task status 任务号` 和 `/task cancel 任务号`。发送后无法确认的通知可从任务详情核对，程序保留结果供查询。

## 自主工坊

工坊依赖 PostgreSQL 和独立 worker。从项目根目录启动 FastAPI，再在第二个 Python 终端激活同一环境并执行：

    python -m kamten --config kamten.toml worker --concurrency 2

前端仍在 frontend 目录执行 npm run dev，打开 http://127.0.0.1:5176/ 后选择「工坊」。勾选「启用工坊」并保存，再填写本次工作说明，点击「启动工坊」。运行完成后可查看阶段并下载报告。离线演示秒数大于零时会生成固定报告，设为零时使用 worker 的模型配置。

每日调度按 UTC 小时处理。首尾相同表示全天，跨午夜窗口只触发一次。前台策略「暂停」会收回本次工作租约，在回复完成后重新派发。「继续，并合并发言记录」会照常回复聊天，并把收到的前台发言计入工坊报告。前台请求号和回复保留七天以支持重试。

GitHub 和 QQ 空间都可以通过固定事件重放验证去重。真实 GitHub 轮询需在后端环境设置 KAMTEN_GITHUB_REPOS（逗号分隔的 owner/repository），服务要求鉴权时再设置 KAMTEN_GITHUB_TOKEN。启动后选择已授权仓库，点击「开始监控」。追赶范围由 GitHub 事件列表的保留窗口决定。

QQ 空间发布使用模拟账号。在工坊中保存发布预览，核对正文后显式确认。勾选模拟首次失败，可以测试重试和稳定回执。

## 连接模型

在本地 `kamten.toml` 末尾填写 OpenAI 兼容服务的连接信息，启动后端时会读取该配置。

    [model]
    name = "你的模型名称"
    base_url = "https://example.invalid/v1"
    api_key = "你的 API Key"

对应的环境变量 `KAMTEN_MODEL`、`KAMTEN_BASE_URL` 和 `KAMTEN_API_KEY` 可以逐项覆盖文件设置。如需备用服务，可设置 `KAMTEN_FALLBACK_MODEL`、`KAMTEN_FALLBACK_BASE_URL` 和 `KAMTEN_FALLBACK_API_KEY`。

`kamten doctor` 检查配置格式。发起一轮聊天可以验证与模型服务的连接及鉴权。

## 角色风格

角色的提示词由 `src/kamten/persona/prompt.py` 统一生成，按身份、职责、边界、语气、关系五段组织。职责和边界对所有风格一致，风格只替换身份和语气，换风格不会把行为约束改丢。

    KAMTEN_PERSONA_NAME=Kamten          # 角色自称，1 至 30 个可见字符
    KAMTEN_PERSONA_STYLE=companion      # companion、consultant、crisp、warm

| 风格 | 适用场景 | 表达特点 |
| --- | --- | --- |
| `companion`（默认） | 日常陪伴、长期相处 | 口语、短句，先接住情绪再说事，允许自己的看法 |
| `consultant` | 技术问题、方案取舍 | 先结论后依据，多方案列取舍并给推荐 |
| `crisp` | 快速执行、脚本化使用 | 短句，先动作后解释，一次推进一件事 |
| `warm` | 群聊、温和陪聊 | 先接住处境再给建议，适度玩笑 |

职责段落明确要求：能查证的不猜（时间用 `current_time`，字数用 `count_text`，聊过的内容先查记忆），耗时工作交给后台任务，不确定就说明并给出下一步。低精力或静默时段只压缩篇幅，结论、数字和下一步不会省略。

### 关系阶段

提示词还会带一段关系说明，由已保存的记忆条数和认识天数推出，不需要额外配置：

| 阶段 | 条件 | 行为 |
| --- | --- | --- |
| `new` | 记忆少于 3 条 | 保持距离，不假装记得没发生的事，不打听私事 |
| `familiar` | 已聊过几次 | 可以自然接上之前的话题，语气放松 |
| `close` | 记忆 ≥ 10 条且认识满 7 天 | 更直接、少客套，可以玩笑和主动关心 |

阶段只影响距离和主动程度，不影响事实准确性。相关实现见 `src/kamten/persona/relationship.py`。

## 记忆与身份

记忆、笔记、精力和角色状态属于「人」，消息历史属于「一次会话」。所以换一个对话、换成命令行，或者重启之后，它仍然记得你：

| 入口 | 会话范围 | 记忆主体 |
| --- | --- | --- |
| 网页每个对话 | `web:<编号>` | `owner` |
| 命令行 | `cli:<会话名>` | `owner` |
| QQ 私聊 | `qq:<机器人>:private:<用户>` | 同范围 |
| QQ 群 | `qq:<机器人>:group:<群号>` | 同范围 |

网页里新开一个对话，历史是空的，但笔记和长期记忆还在；QQ 私聊按用户、群聊按群各自独立，**群里说过的内容不会进入主人的私人记忆**。升级到这一版时，旧数据按范围前缀自动归到 `owner`，不需要手工迁移。

`kamten memory list`、`kamten memory search` 查看的就是这个人的记忆；`kamten memory forget --yes` 会删除当前会话的历史，并清空这个人在所有入口留下的记忆。

## 工具

聊天支持受限的只读工具调用。离线示例可统计字符数，连接兼容模型后可按需使用字符统计和 UTC 时间查询。可用 `--max-rounds` 和 `--turn-timeout` 调整每轮会话的预算。配置日志级别为 INFO 可查看模型轮次、工具结果状态和停止原因。

## QQ 通道

在 NapCat 启用 OneBot 11 正向 WebSocket。通过本地环境提供 `KAMTEN_QQ_URL` 和机器人账号 `KAMTEN_QQ_SELF_ID`。已启用鉴权时设置 `KAMTEN_QQ_TOKEN`。用逗号分隔的数字 ID 设置 `KAMTEN_QQ_USERS`、`KAMTEN_QQ_GROUPS` 或 `KAMTEN_QQ_ADMINS`，至少配置一种。远程连接使用 WSS。

    kamten doctor --qq
    kamten qq

私聊即时入队，群聊合并短时间内的消息，被提及时才接话。管理员在私聊中可使用 `/status`、`/pause`、`/resume`、`/model` 和 `/poke`。若 NapCat 与助手能读取同一允许目录，可在本地设置 `KAMTEN_QQ_FILE_ROOT`，再用 `/send 相对路径` 发送文件。图片、富文本和附件可以由网关处理。设置本地环境变量 `KAMTEN_QQ_MEDIA_ROOT` 后，程序只读取 NapCat 在该共享目录内导出的文件。设置 `KAMTEN_MEDIA_ROOT` 后可归档附件和群快照。

## 图片与媒体

    kamten chat "这张图讲了什么？" --image input.jpg
    kamten media generate "暖色海报" --output preview.jpg
    kamten media generate "调整成暖色" --reference input.jpg --output edited.jpg

图片理解可使用原生视觉（在对应模型配置设 `KAMTEN_NATIVE_VISION=1` 或 `KAMTEN_FALLBACK_NATIVE_VISION=1`），或独立描述模型（`KAMTEN_VISION_MODEL`、`KAMTEN_VISION_BASE_URL`、`KAMTEN_VISION_API_KEY`）。没有可用视觉模型时，只说明图片格式和尺寸。设置 `KAMTEN_IMAGE_MODEL`、`KAMTEN_IMAGE_BASE_URL` 及服务所需的 `KAMTEN_IMAGE_API_KEY` 后可调用兼容图像服务，离线模式生成标注为本地预览的图片。

在 QQ 可使用 `/snapshot`、`/snapshots 关键词` 保存和搜索本群快照。回复合并转发消息并发送 `/forward 页码` 可翻页。表情素材可通过 `kamten media sticker-import 图片 标签` 导入，在相同会话用 `/sticker 关键词` 选取。管理员私聊可用 `/draw 提示词` 生成图片。

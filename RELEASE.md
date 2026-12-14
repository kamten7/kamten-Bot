# 发布与交付手册

本手册对应第十步“全链路验收、评测与发布”。当前版本 0.1.0 的离线核心已经
完成固定评测，真实第三方服务的验证边界见文末；未实测的能力不记为已验收。

## 一条命令开始

环境要求只有 Python 3.11+。首次运行需要能获取 Python 依赖，之后的离线演示和
固定评测不需要账号、密钥或外部服务。脚本会复用项目现有的 `.venv`；没有时创建
虚拟环境，并在无法导入项目时执行一次可编辑安装。

| 目的 | 命令 |
| --- | --- |
| 启动离线网页演示 | `python scripts/demo.py` |
| 在终端跑短演示 | `python scripts/demo.py tour` |
| 复跑固定评测集 | `python scripts/demo.py eval` |
| 指定评测报告位置 | `python scripts/demo.py eval --output build/evaluation/latest.json` |
| 复现串行视觉描述对照 | `python scripts/demo.py eval --variant control` |
| 复现并发视觉描述改动 | `python scripts/demo.py eval --variant treatment` |

默认网页地址为 `http://127.0.0.1:8765/`，按 Ctrl+C 结束。离线模式使用固定模拟
回复和本地图像预览，历史仅在进程内保存；任务、工坊、长期记忆需要 PostgreSQL，
完整启动方式见 [README](README.md)。

如果已经安装过项目，也可以直接运行 `kamten eval --output build/evaluation/latest.json`。
评测结束会在终端打印 JSON 摘要；完整逐例轨迹写入指定报告，失败用例退出码为 1。

## 短演示脚本

### 终端演示

执行 `python scripts/demo.py tour`。脚本依次展示：

1. `kamten doctor` 输出“kamten-Bot 离线配置正常”。
2. 发送“你好”，助手回复“你好，我在。今天想聊点什么？”。
3. 发送“统计字符：kamten-Bot”，模型发起 `count_text` 工具调用，最终回复
   “这段文字有 10 个字符。”，体现模型到工具再回到模型的完整链路。

### 网页演示

执行 `python scripts/demo.py`，打开 `http://127.0.0.1:8765/`：

1. 在“对话”发送“你好”，观察字幕式回复；再发送“统计字符：你好”，确认回复
   “这段文字有 2 个字符。”。
2. 切换到“记忆”，可以查看临时会话提示；离线无数据库时不提供持久记忆。
3. 切换到“创作”，离线生成一张带 `OFFLINE PREVIEW` 标记的预览并下载。
4. 窄屏或浏览器开发者工具切到 390×844，确认调谐带可切台位、输入框仍可发送。

完整的多进程演示（PostgreSQL、Redis、独立 worker、任务通知、工坊和模拟发布）
按 [README 的部署章节](README.md#部署与验证) 操作；它需要本机 Docker 与本地配置。

### 评测与改动对照

固定评测集包含 43 条合成样本，六个能力面各有样本：普通问答、工具链、记忆、
图像、后台任务、失败恢复。每条样本有可判定的检查条件；全部汇总真实通过率、
模型调用次数、工具调用次数、P50/P95 延迟和可取得的 token 用量。离线模型不返回
服务商用量且没有配置计价，因此 token 与货币成本明确记为空，不填估算值。

2026-12-14 在本机 Windows、CPython 3.12.14 上使用同一数据集
SHA-256 `8673cf02df53dd7044ec5954084fb9a5d40f514a1ae0722a11884eee446015d5`
得到以下对照。耗时随机器和负载变化，固定数据集、相同环境与开关才是复现条件。

| 指标 | 改动前基线 | 串行对照组 `control` | 并发改动组 `treatment` |
| --- | ---: | ---: | ---: |
| 通过样本 | 43/43 | 43/43 | 43/43 |
| 模型调用 / 工具调用 | 56 / 10 | 56 / 10 | 56 / 10 |
| 整体 P50 / P95（ms） | 0.993 / 75.079 | 0.953 / 91.669 | 0.941 / 65.801 |
| 图像分类 P50 / P95（ms） | 64.493 / 137.916 | 68.727 / 109.242 | 61.117 / 79.738 |
| 2 张、3 张、含失败回退的 3 张多图耗时（ms） | 63.537 / 92.686 / 137.916 | 60.534 / 91.669 / 109.242 | 29.887 / 31.686 / 30.954 |

改动把同一轮里不同图片的描述请求并发执行，图片说明仍按输入顺序拼接；同一轮
重复图片只描述一次，单张失败仍只回退该图片的元数据，不改变其他图片的说明。
两组的通过数、模型调用数、工具调用数完全一致，失败样本均为 0，三个多图用例
合计 8 次视觉调用。复现时用 `--variant control` 与 `--variant treatment`，并先核对
报告中的数据集摘要和 `environment.variant`。

## 发布检查表

发布前逐项执行并保留终端输出或报告；本版本的本地实测结果记录在本地
`docs/10-evaluation-release.md`，原始评测报告保存在本地 `docs/evidence/`。

- [x] `ruff check .` 与 `ruff format --check .` 通过。
- [x] `python -m unittest discover -s tests -v` 通过；配置
  `KAMTEN_TEST_DATABASE_URL` 和 `KAMTEN_TEST_REDIS_URL` 时数据库用例不再跳过。
- [x] `python -m kamten eval --output build/evaluation/latest.json` 显示全部固定样本
  通过；`control` 和 `treatment` 的数据集摘要、通过数与调用数一致。
- [x] 在 `frontend/` 执行 `npm ci` 和 `npm run build` 成功。
- [x] `kamten release gate` 通过，摘要、各步骤输出和退出码已保留。
- [x] `docker compose --profile app up -d --build --wait` 后 api、worker 健康；
  `/livez` 为 200，`/healthz` 为 200，重载或重启后保存的数据仍可读取。
- [x] 代码提交与本地验收记录索引一致；不把本地配置、运行输出或 AI 工具工作文档
  带入提交。
- [x] 对外发布时按下表说明哪些能力仅为离线或模拟验收，不把模拟结果写成真实
  第三方实测。
- [x] CI 配置包含 Python 3.11–3.13 离线检查、Node 前端构建，以及连接真实
  PostgreSQL/pgvector 与 Redis 的集成作业；工作流已通过本地 YAML 解析，远端运行
  记录以 GitHub Actions 页面为准。

本地跑集成用例前先停止与测试库相连的项目 `api` 和 `worker`，尤其不能让 worker
消费同一数据库中尚未隔离的任务。本阶段第一次验证门运行时有本地 worker 在运行，
两项任务队列测试被抢走而失败；停止 `api`、`worker` 后重新运行，完整验证门通过。
失败制品保留用于诊断，没有删除或改写成通过。

## 本次本地验证结果

2026-12-15 在 Windows、CPython 3.12.14、Node.js 24.18.0、Docker Compose 可用环境上：

- Ruff 检查与格式检查通过，共检查 132 个 Python 文件。
- 配置本机 PostgreSQL 与 Redis 后，完整测试 `Ran 125 tests in 98.419s`，全部通过，
  包含旧版数据库升级、真实中间件、进程重启、工坊和新增评测用例。
- `npm ci` 安装锁文件依赖成功，`npm run build` 生成 `frontend/dist/` 产物，10 个
  模块完成转换，构建无错误。
- `kamten eval` 的 43 条固定样本全部通过，模型调用 56 次、工具调用 10 次；失败
  样本 0。对照报告与实测数值见上一节。
- `kamten release gate --artifacts build/release-gate/stage10-final-rerun` 五步全过：
  style 78 ms、format 47 ms、tests 93.391 s（`Ran 125 tests ... OK`）、
  dry-start 1.406 s、HTTP 探针 200 `{"status":"ok"}`；摘要保存到对应制品目录。
- `docker compose --profile app up -d --build --wait` 后 PostgreSQL、Redis、api、
  worker 均健康。容器网页返回 200；发送“统计字符：容器验收”得到“这段文字有 4 个
  字符。”；提交 1 秒联调任务后状态为 `done`，产物首行为“联调任务已完成。输入共
  8 个字符。”。重启 api 容器后，同一会话仍有 2 条消息，同一任务仍为 `done`、
  尝试 1 次；`/livez` 为 alive、`/healthz` 为 ok。
- 容器内可读到新增透传的模型策略、视觉、图像、embedding、角色主动行为、聚焦和
  日志配置项。首次容器实际构建与启动、网页与任务闭环、重启持久化均有本地记录。

## 第三方验收边界

| 能力 | 已完成的验证 | 仍需真实环境确认 |
| --- | --- | --- |
| 主备对话模型、流式输出、工具调用 | 离线确定性模型、回环 HTTP 假服务、固定评测集 | 兼容服务商密钥下的真实请求、限额和返回格式差异 |
| 混合记忆召回 | 本机 PostgreSQL/pgvector、Redis、离线词特征向量 | 远程 embedding 服务与真实语义样本质量 |
| 视觉理解、图像生成与编辑 | 本地图片校验、离线预览、回环 HTTP 服务 | 真实视觉和图像服务、硬件摄像头采集 |
| QQ 私聊、群聊、附件与通知 | 模拟 OneBot 网关和回放 | 真实 NapCat、QQ 账号、群文件与共享目录权限 |
| GitHub 仓库事件 | 固定事件、游标和去重夹具 | 真实仓库、令牌、限流和网络波动 |
| QQ 空间发布 | 草稿、确认、重试、取消和去重，使用模拟发布器 | 当前没有真实平台发布适配器，真实发布不在本版本承诺范围 |
| 浏览器与 Android 聚焦 | 自建演示页面、Android 自建靶应用与 ADB 验收 | 非自建页面或真实设备上的通用操作不在当前范围 |
| 容器、持久化、故障恢复 | 本机 Docker Compose、PostgreSQL、Redis、进程重启 | 生产主机长期运行、备份恢复与外部网络环境 |

## 来源、素材与贡献

- 记录中的参考项目为 Yuki-Chan-Bot 的可运行主线，核对版本 `508de36`，用作能力
  范围对照；kamten-Bot 的模块、数据模型、界面和图示为独立实现。
- 仓库未登记直接复用的外部代码或素材。Android 演示靶应用和内置图片样本均为
  项目内自建；运行依赖及版本固定在 [pyproject.toml](pyproject.toml) 与
  [frontend/package-lock.json](frontend/package-lock.json)。
- 可核对的 Git 提交作者为 `kamten07`；仓库历史未记录可单独署名的其他协作者。
  本阶段新增的验收、评测、并发改动和各次提交见本地阶段记录。
- 仓库当前没有附许可证文件；公开再分发前由权利人确认并补充许可条款。

# kamten-Bot

kamten-Bot 是一款以知性姐姐为角色的异步 AI 聊天搭子。项目围绕随作息变化的精力、结合语义与关键词的双池长效记忆，以及多模态视觉感知展开。

支持离线会话，也可以连接 OpenAI 兼容模型。离线会话使用固定的模拟回复。

## 本地运行

需要 Python 3.11+。先在虚拟环境中运行 `python -m pip install .`，再执行以下命令。

    kamten doctor
    kamten chat "你好"
    kamten chat "统计字符：你好"
    kamten chat
    python -m unittest discover -s tests -v

交互模式按 Ctrl+D（Windows 上为 Ctrl+Z 后回车）退出。会话历史保存在当前进程内。离线启动后无需模型密钥或网络。

## 本地网页

    kamten web
    kamten --config kamten.toml web

启动后打开 `http://127.0.0.1:8765`。浏览器可以聊天、上传图片、管理当前会话的笔记并生成图片。传入本地存储配置可在重启后恢复会话。使用 `web --port` 可指定其他本机端口。

## 后台任务

后台任务使用同一 PostgreSQL，并由单独进程执行。先用本地存储配置启动执行器，再打开网页提交任务。

    kamten --config kamten.toml worker --concurrency 2
    kamten --config kamten.toml web

在网页左侧打开「任务」。首次联调保留「使用 8 秒联调任务」勾选。提交后可切回对话，稍后查看状态记录和下载文本报告。命令行可用 `task submit`、`task list`、`task status`、`task result`、`task cancel` 和 `task inbox`。已查看的通知可用 `task ack` 确认。

QQ 白名单会话可用 `/task submit 内容`、`/task list`、`/task status 任务号` 和 `/task cancel 任务号`。发送后无法确认的通知可从任务详情核对，程序保留结果供查询。

## 连接模型

设置 `KAMTEN_MODEL` 和 `KAMTEN_BASE_URL` 后使用兼容接口。服务要求鉴权时，从本地环境提供 `KAMTEN_API_KEY`。如需备用服务，可设置对应的 `KAMTEN_FALLBACK_MODEL`、`KAMTEN_FALLBACK_BASE_URL` 和 `KAMTEN_FALLBACK_API_KEY`。

`kamten doctor` 检查配置格式。发起一轮聊天可以验证与模型服务的连接及鉴权。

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

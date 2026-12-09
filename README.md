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

## 连接模型

设置 `KAMTEN_MODEL` 和 `KAMTEN_BASE_URL` 后使用兼容接口。服务要求鉴权时，从本地环境提供 `KAMTEN_API_KEY`。如需备用服务，可设置对应的 `KAMTEN_FALLBACK_MODEL`、`KAMTEN_FALLBACK_BASE_URL` 和 `KAMTEN_FALLBACK_API_KEY`。

`kamten doctor` 检查配置格式。发起一轮聊天可以验证与模型服务的连接及鉴权。

## 工具

聊天支持受限的只读工具调用。离线示例可统计字符数，连接兼容模型后可按需使用字符统计和 UTC 时间查询。可用 `--max-rounds` 和 `--turn-timeout` 调整每轮会话的预算。配置日志级别为 INFO 可查看模型轮次、工具结果状态和停止原因。

# kamten-Bot

kamten-Bot 是一款以知性姐姐为角色的异步 AI 聊天搭子。项目围绕随作息变化的精力、结合语义与关键词的双池长效记忆，以及多模态视觉感知展开。

当前版本提供离线会话。它使用固定的模拟回复来验证 CLI、配置和会话接口，运行时仅依赖 Python 3.11+ 标准库。

## 本地运行

PowerShell

    $env:PYTHONPATH = "src"
    python -m kamten doctor
    python -m kamten chat "你好"
    python -m kamten chat
    python -m unittest discover -s tests -v

交互模式按 Ctrl+D（Windows 上为 Ctrl+Z 后回车）退出。会话历史保存在当前进程内。离线启动后无需模型密钥或网络。

也可以用 `python -m pip install .` 安装 `kamten` 命令。首次安装可能需要下载构建工具。

## 设计参考

项目参考 [Yuki-Chan-Bot](https://github.com/Eganchiyu/Yuki-Chan-Bot) 的异步会话与聊天助手架构。本阶段的代码是独立实现。

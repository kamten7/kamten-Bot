"""集中配置控制台与滚动文件日志。

设计参照 Java 项目的 logback：进程启动时配置一次根日志器，业务代码只按
模块获取 logger。每条日志自动带上进程角色、请求编号和会话轮次，HTTP 请求、
模型轮次和工具调用可以用同一个编号串起来。

服务器类命令把日志写到标准输出，命令行聊天仍写到标准错误，避免日志混进
回复正文。文件日志按进程角色分开，多个进程同时运行也不会争用同一个文件。
"""

import logging
import os
import re
import sys
from contextvars import ContextVar, Token
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock

# 单个文件的大小上限和保留份数，避免长期运行占满磁盘。
MAX_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 5
# 这些命令是长驻服务，日志写标准输出；其余命令保留标准错误。
STDOUT_ROLES = frozenset({"api", "web", "worker", "qq"})
# 关闭文件日志时可用的取值，方便测试和容器只收集标准输出的场景。
DISABLED_VALUES = frozenset({"0", "off", "false", "no", "none"})

# 请求编号和会话轮次只在当前异步任务中可见，避免并发会话串线。
_REQUEST_ID: ContextVar[str] = ContextVar("kamten_log_request", default="")
_TURN_ID: ContextVar[str] = ContextVar("kamten_log_turn", default="")

_LOCK = Lock()
_ROLE = "app"
_FILE: Path | None = None

LOGGER = logging.getLogger(__name__)

# 终端颜色只修饰级别文字，便于在输出里快速定位错误。
COLORS = {
    "DEBUG": "\x1b[36m",
    "INFO": "\x1b[32m",
    "WARNING": "\x1b[33m",
    "ERROR": "\x1b[31m",
    "CRITICAL": "\x1b[1;31m",
}
RESET = "\x1b[0m"


class _ContextFilter(logging.Filter):
    """把请求编号、轮次和进程角色补充到每条日志记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """写入固定的扩展字段，始终返回 True 以保留日志。"""
        record.role = _ROLE
        fields = []
        request_id = _REQUEST_ID.get()
        if request_id:
            fields.append(f"req={request_id}")
        turn_id = _TURN_ID.get()
        if turn_id:
            fields.append(f"turn={turn_id}")
        record.context = (" [" + " ".join(fields) + "]") if fields else ""
        return True


class _ColorFormatter(logging.Formatter):
    """在支持颜色的终端里给级别文字着色，不改变其余布局。"""

    def format(self, record: logging.LogRecord) -> str:
        """先按普通格式生成文本，再替换第一次出现的级别名称。"""
        text = super().format(record)
        color = COLORS.get(record.levelname)
        if color:
            text = text.replace(
                record.levelname, f"{color}{record.levelname}{RESET}", 1
            )
        return text


def bind_request_id(value: str) -> Token | None:
    """把 HTTP 请求编号绑定到当前异步任务，空值返回空标记。"""
    return _REQUEST_ID.set(value) if value else None


def reset_request_id(token: Token | None) -> None:
    """恢复进入请求前的编号，空标记直接忽略。"""
    if token is not None:
        _REQUEST_ID.reset(token)


def bind_turn(turn_id: str) -> Token | None:
    """把会话轮次编号绑定到当前异步任务，空值返回空标记。"""
    return _TURN_ID.set(turn_id) if turn_id else None


def reset_turn(token: Token | None) -> None:
    """恢复进入本轮前的轮次编号，空标记直接忽略。"""
    if token is not None:
        _TURN_ID.reset(token)


def current_turn_id() -> str:
    """返回当前异步任务绑定的轮次编号，没有绑定时为空字符串。"""
    return _TURN_ID.get()


def log_file() -> Path | None:
    """返回当前进程使用的日志文件，只输出到终端时为空。"""
    return _FILE


def reset_logging() -> None:
    """移除本模块安装的处理器，主要供测试恢复全局状态。"""
    global _FILE
    with _LOCK:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "_kamten_handler", False):
                root.removeHandler(handler)
                handler.close()
        _FILE = None


def _safe_role(role: str) -> str:
    """把角色名限制为小写字母、数字和连字符，用于文件名。"""
    cleaned = re.sub(r"[^a-z0-9-]+", "-", str(role).lower()).strip("-")
    return cleaned or "app"


def _supports_color(stream: object) -> bool:
    """根据环境变量和终端能力判断是否启用颜色。"""
    forced = os.environ.get("KAMTEN_LOG_COLOR", "").strip().lower()
    if forced in DISABLED_VALUES:
        return False
    if forced in {"1", "on", "true", "yes"}:
        return True
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _file_target(role: str, directory: Path | str | None) -> Path | None:
    """解析日志文件位置。KAMTEN_LOG_FILE 优先于目录配置。"""
    raw_file = os.environ.get("KAMTEN_LOG_FILE", "").strip()
    if raw_file.lower() in DISABLED_VALUES:
        return None
    if raw_file:
        return Path(raw_file).expanduser().resolve()
    raw_dir = (
        directory if directory is not None else os.environ.get("KAMTEN_LOG_DIR", "logs")
    )
    return (Path(raw_dir).expanduser() / f"kamten-{role}.log").resolve()


def setup_logging(
    level: str = "INFO",
    *,
    role: str = "app",
    console: bool = True,
    directory: Path | str | None = None,
) -> Path | None:
    """配置根日志器，返回实际写入的日志文件。

    level 为日志级别名称，无效值按 INFO 处理；role 决定日志文件名和输出流；
    directory 为空时读取 KAMTEN_LOG_DIR，默认使用当前目录下的 logs。
    文件无法创建时退化为只写终端，不影响进程启动。
    """
    global _ROLE, _FILE
    numeric = getattr(logging, str(level).upper(), None)
    if not isinstance(numeric, int):
        numeric = logging.INFO
    safe_role = _safe_role(role)
    formatter_format = (
        "%(asctime)s %(levelname)-8s [%(role)s:%(process)d]%(context)s "
        "%(name)s - %(message)s"
    )

    reset_logging()
    with _LOCK:
        _ROLE = safe_role
        root = logging.getLogger()
        root.setLevel(numeric)

        if console:
            stream = sys.stdout if safe_role in STDOUT_ROLES else sys.stderr
            handler = logging.StreamHandler(stream)
            handler.setFormatter(
                _ColorFormatter(formatter_format)
                if _supports_color(stream)
                else logging.Formatter(formatter_format)
            )
            handler.addFilter(_ContextFilter())
            handler._kamten_handler = True
            root.addHandler(handler)

        target = _file_target(safe_role, directory)
        _FILE = None
        if target is not None:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                file_handler = RotatingFileHandler(
                    target,
                    maxBytes=MAX_BYTES,
                    backupCount=BACKUP_COUNT,
                    encoding="utf-8",
                    errors="backslashreplace",
                    delay=True,
                )
            except OSError:
                LOGGER.warning("日志文件不可写，本次只输出到终端：%s", target)
            else:
                file_handler.setFormatter(logging.Formatter(formatter_format))
                file_handler.addFilter(_ContextFilter())
                file_handler._kamten_handler = True
                root.addHandler(file_handler)
                _FILE = target

    return _FILE

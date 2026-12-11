"""读取通用 TOML 配置，并用环境变量覆盖对应字段。"""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class SettingsError(ValueError):
    """表示配置文件无法读取、格式无效或字段取值错误。"""

    pass


@dataclass(frozen=True, slots=True)
class Settings:
    """保存会话、存储、日志和本地主模型配置。"""

    # 命令行未指定会话时使用的默认会话标识。
    session: str = "local"
    # 控制日志输出范围的级别名称。默认 INFO，启动和每轮会话都会留下记录。
    log_level: str = "INFO"
    # 持久化数据库连接地址。空值使用进程内历史，连接凭据不参与对象展示。
    database_url: str | None = field(default=None, repr=False)
    # 可选的 Redis 缓存连接地址，连接凭据不参与对象展示。
    redis_url: str | None = field(default=None, repr=False)

    # 本地文件中的主模型参数，兼容现有模型配置键名，并隐藏凭据。
    model_env: Mapping[str, str] = field(default_factory=dict, repr=False)


def _model_env(section: object) -> dict[str, str]:
    """校验模型配置字段，并转换为现有路由器使用的键名。"""
    fields = {
        "name": "KAMTEN_MODEL",
        "base_url": "KAMTEN_BASE_URL",
        "api_key": "KAMTEN_API_KEY",
    }
    if not isinstance(section, dict) or section.keys() - fields.keys():
        raise SettingsError("model 必须是只含 name、base_url 和 api_key 的配置表")
    result = {}
    for field_name, value in section.items():
        if not isinstance(value, str):
            raise SettingsError(f"model.{field_name} 必须是字符串")
        result[fields[field_name]] = value
    return result


def load_settings(path: Path | None, env: Mapping[str, str]) -> Settings:
    """加载 TOML 配置并应用环境变量覆盖。

    path 为空时使用默认值。校验错误只报告相关字段或文件问题。
    """
    data: dict[str, Any] = {}
    if path is not None:
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except OSError as exc:
            raise SettingsError("config 无法读取") from exc
        except (ValueError, UnicodeError) as exc:
            raise SettingsError("config TOML 格式无效") from exc

    if data.keys() - {"session", "log_level", "database_url", "redis_url", "model"}:
        raise SettingsError("config 含有未知字段")

    defaults = Settings()
    session = env.get("KAMTEN_SESSION", data.get("session", defaults.session))
    level = env.get("KAMTEN_LOG_LEVEL", data.get("log_level", defaults.log_level))
    if not isinstance(session, str) or not session.strip():
        raise SettingsError("session 必须是非空字符串")
    if not isinstance(level, str) or level.upper() not in {
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    }:
        raise SettingsError("log_level 必须是有效日志级别")
    raw_url = env.get("KAMTEN_DATABASE_URL", data.get("database_url", ""))
    if not isinstance(raw_url, str):
        raise SettingsError("database_url 必须是字符串")
    database_url = raw_url.strip() or None
    if database_url is not None:
        try:
            url = urlsplit(database_url)
            if (
                url.scheme not in {"postgres", "postgresql"}
                or not url.hostname
                or not url.path.strip("/")
                or url.port == 0
            ):
                raise ValueError
        except ValueError:
            raise SettingsError("database_url 需要有效的 PostgreSQL 连接地址") from None
    raw_cache = env.get("KAMTEN_REDIS_URL", data.get("redis_url", ""))
    if not isinstance(raw_cache, str):
        raise SettingsError("redis_url 必须是字符串")
    redis_url = raw_cache.strip() or None
    if redis_url is not None:
        try:
            url = urlsplit(redis_url)
            if (
                url.scheme not in {"redis", "rediss"}
                or not url.hostname
                or url.port == 0
            ):
                raise ValueError
        except ValueError:
            raise SettingsError("redis_url 需要有效的 Redis 连接地址") from None
    return Settings(
        session.strip(),
        level.upper(),
        database_url,
        redis_url,
        _model_env(data.get("model", {})),
    )

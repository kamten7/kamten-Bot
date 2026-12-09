import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class SettingsError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Settings:
    session: str = "local"
    log_level: str = "WARNING"


def load_settings(path: Path | None, env: Mapping[str, str]) -> Settings:
    data: dict[str, Any] = {}
    if path is not None:
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except OSError as exc:
            raise SettingsError("config 无法读取") from exc
        except (ValueError, UnicodeError) as exc:
            raise SettingsError("config TOML 格式无效") from exc

    if data.keys() - {"session", "log_level"}:
        raise SettingsError("config 含有未知字段，可用字段为 session 和 log_level")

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
    return Settings(session.strip(), level.upper())

"""提供模块命令和可由 IDE 直接运行的后端入口。"""

import os
import sys
from pathlib import Path

from kamten.channels.cli import main


def _backend_args() -> list[str]:
    """从 IDE 直接启动时，在仓库根目录读取本地配置。"""
    root = Path(__file__).resolve().parents[2]
    os.chdir(root)
    config = root / "kamten.toml"
    return ["--config", str(config), "api"] if config.is_file() else ["api"]


if __name__ == "__main__":
    args = _backend_args() if not __package__ and len(sys.argv) == 1 else None
    raise SystemExit(main(args))

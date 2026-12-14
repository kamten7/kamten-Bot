"""一条命令准备本地环境并启动离线演示、短演示或固定评测。"""

import argparse
import os
import subprocess
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def project_python() -> Path:
    """返回项目虚拟环境的解释器路径，Windows 与类 Unix 使用不同目录。"""
    scripts = "Scripts" if os.name == "nt" else "bin"
    executable = "python.exe" if os.name == "nt" else "python"
    return ROOT / ".venv" / scripts / executable


def can_import(python: Path) -> bool:
    """检查该解释器能否从项目根目录导入 kamten 包。"""
    completed = subprocess.run(
        [str(python), "-c", "import kamten"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return completed.returncode == 0


def prepare_python() -> Path:
    """创建缺失的虚拟环境，并在尚未安装项目时执行一次可编辑安装。"""
    python = project_python()
    if not python.is_file():
        print("首次运行：正在创建项目虚拟环境并安装依赖……", flush=True)
        venv.EnvBuilder(with_pip=True).create(ROOT / ".venv")
    if not can_import(python):
        print("正在安装项目依赖……", flush=True)
        installed = subprocess.run(
            [str(python), "-m", "pip", "install", "-e", ".[test]"],
            cwd=ROOT,
            check=False,
        )
        if installed.returncode != 0:
            raise SystemExit("依赖安装失败，请检查网络与 Python 包索引后重试")
    return python


def run_project(python: Path, arguments: list[str]) -> int:
    """使用项目解释器执行 kamten 命令，并把退出码原样返回给调用方。"""
    completed = subprocess.run(
        [str(python), "-m", "kamten", *arguments],
        cwd=ROOT,
        check=False,
    )
    return completed.returncode


def parser() -> argparse.ArgumentParser:
    """构造带网页、评测和短演示三个入口的命令行解析器。"""
    command = argparse.ArgumentParser(
        description="kamten-Bot 离线演示入口：首次运行会准备 .venv 并安装项目。"
    )
    actions = command.add_subparsers(dest="action")
    web = actions.add_parser("web", help="启动离线网页演示（未指定动作时默认）")
    web.add_argument("--port", type=int, default=8765, help="本机网页监听端口")
    evaluate = actions.add_parser("eval", help="复跑固定离线评测集")
    evaluate.add_argument(
        "--output",
        default="build/evaluation/latest.json",
        help="评测 JSON 报告相对项目根目录的输出位置",
    )
    evaluate.add_argument(
        "--variant",
        choices=("default", "control", "treatment"),
        default="default",
        help="default 为当前实现，control 为串行视觉描述，treatment 为并发描述",
    )
    actions.add_parser("tour", help="在终端运行离线问答与字符统计短演示")
    return command


def tour(python: Path) -> int:
    """依次运行自检、普通问答和字符统计，每一步失败时立即返回原退出码。"""
    steps = (
        (["doctor"], "1/3 配置自检"),
        (["chat", "你好"], "2/3 普通问答"),
        (["chat", "统计字符：kamten-Bot"], "3/3 工具调用"),
    )
    for arguments, title in steps:
        print(f"\n=== {title} ===", flush=True)
        code = run_project(python, arguments)
        if code != 0:
            return code
    return 0


def main(argv: list[str] | None = None) -> int:
    """解析动作、准备离线运行环境，再执行网页服务、评测或终端短演示。"""
    args = parser().parse_args(argv)
    action = args.action or "web"
    if action == "web" and not hasattr(args, "port"):
        args.port = 8765
    python = prepare_python()
    if action == "web":
        return run_project(python, ["web", "--port", str(args.port)])
    if action == "eval":
        return run_project(
            python,
            [
                "eval",
                "--variant",
                args.variant,
                "--output",
                str(ROOT / args.output),
            ],
        )
    return tour(python)


if __name__ == "__main__":
    raise SystemExit(main())

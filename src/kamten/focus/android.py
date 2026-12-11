"""通过固定的 ADB 请求操作自建 Android 测试应用。"""

import asyncio
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import subprocess
from xml.etree import ElementTree

from kamten.focus.demo import Demo, Step, Transition, advance
from kamten.focus.modes import Focus, FocusDenied, Mode

PACKAGE = "io.kamten.focusdemo"
ACTIVITY = PACKAGE + "/.MainActivity"
STATES = {"ready", "selected", "done"}


class AndroidBridge:
    """将单个模拟器绑定到当前有效的 Android 聚焦授权。"""

    def __init__(self, focus: Focus, adb: str, serial: str) -> None:
        """限定为本地 ADB 程序和指定 Android 模拟器。"""
        executable = Path(adb).expanduser().resolve()
        if not executable.is_file() or executable.name.lower() not in {
            "adb",
            "adb.exe",
        }:
            raise ValueError("KAMTEN_FOCUS_ADB 需要指向本地 adb")
        if not re.fullmatch(r"emulator-[0-9]{4,6}", serial):
            raise ValueError("Android 演示只接受 emulator 类型的设备编号")
        self._focus = focus
        self._adb = executable
        self._serial = serial
        self._owner: tuple[str, str] | None = None
        self._gate = asyncio.Lock()

    @asynccontextmanager
    async def _lease(self, scope: str, token: str, *, attach: bool = False):
        """持有设备操作锁，同时核对作用域和模式有效期。"""
        async with self._gate:
            self._focus.require(scope, token, Mode.ANDROID)
            if self._owner is not None and self._owner != (scope, token):
                try:
                    self._focus.require(*self._owner, Mode.ANDROID, touch=False)
                except FocusDenied:
                    self._owner = None
            if attach and self._owner is None:
                self._owner = (scope, token)
            if self._owner != (scope, token):
                raise FocusDenied("请先连接当前会话的模拟器演示")
            yield

    async def _call(self, *args: str) -> bytes:
        """执行由适配器构造的命令，限制耗时和读回大小。"""
        process = await asyncio.create_subprocess_exec(
            str(self._adb),
            "-s",
            self._serial,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 12)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise FocusDenied("模拟器响应超时") from None
        if process.returncode != 0 or len(output) > 8 * 1024 * 1024:
            raise FocusDenied("无法读取模拟器演示")
        return output

    async def _state(self) -> str:
        """仅提取自建应用的状态和固定按钮的无障碍描述。"""
        raw = await self._call("exec-out", "uiautomator", "dump", "/dev/tty")
        begin, end = raw.find(b"<?xml"), raw.rfind(b"</hierarchy>")
        if begin < 0 or end < begin:
            raise FocusDenied("模拟器未显示自建演示控件")
        try:
            tree = ElementTree.fromstring(raw[begin : end + len(b"</hierarchy>")])
        except ElementTree.ParseError:
            raise FocusDenied("无法解析模拟器演示控件") from None
        nodes = {
            node.attrib.get("content-desc", "")
            for node in tree.iter("node")
            if node.attrib.get("package") == PACKAGE
        }
        for state in STATES:
            if f"kamten-state:{state}" in nodes and all(
                f"kamten-action:{action.value}" in nodes for action in Step
            ):
                return state
        raise FocusDenied("请让自建 Android 演示保持在前台")

    async def _activate(self, action: str) -> None:
        """将固定动作发送到自建 Activity。"""
        await self._call(
            "shell", "am", "start", "-W", "-n", ACTIVITY, "--es", "demo_action", action
        )

    async def _verify(self, expected: str) -> None:
        """读取控件树并确认看到的状态与预期一致。"""
        if await self._state() != expected:
            raise FocusDenied("模拟器控件状态与预期不一致")

    async def connect(self, scope: str, token: str, demo: Demo) -> None:
        """启动指定测试应用并从初始状态开始。"""
        async with self._lease(scope, token, attach=True):
            try:
                await self._activate("reset")
                await self._verify("ready")
                self._focus.require(scope, token, Mode.ANDROID)
            except (FocusDenied, OSError):
                self._owner = None
                raise
            demo.state = "ready"
            demo.steps.clear()

    async def observe(self, scope: str, token: str, demo: Demo) -> None:
        """刷新已连接演示的状态。"""
        async with self._lease(scope, token):
            state = await self._state()
            self._focus.require(scope, token, Mode.ANDROID)
            demo.state = state

    async def perform(self, scope: str, token: str, demo: Demo, action: Step) -> None:
        """校验动作前置状态并调用控件，复核后才写入记录。"""
        async with self._lease(scope, token):
            expected = advance(demo.state, action)
            await self._verify(demo.state)
            self._focus.require(scope, token, Mode.ANDROID)
            await self._activate(action.value)
            await self._verify(expected)
            self._focus.require(scope, token, Mode.ANDROID)
            demo.perform(action)

    async def replay(
        self, scope: str, token: str, demo: Demo, macro: list[Transition]
    ) -> None:
        """先验证宏再执行，运行失败时在授权有效的前提下回退。"""
        async with self._lease(scope, token):
            trial = Demo()
            trial.state = demo.state
            trial.replay(macro)
            await self._verify(demo.state)
            try:
                for step in macro:
                    self._focus.require(scope, token, Mode.ANDROID)
                    await self._activate(step.action.value)
                    await self._verify(step.after)
                self._focus.require(scope, token, Mode.ANDROID)
            except (FocusDenied, OSError):
                with suppress(FocusDenied, OSError):
                    self._focus.require(scope, token, Mode.ANDROID, touch=False)
                    await self._state()
                    await self._activate("restore_" + demo.state)
                    await self._verify(demo.state)
                raise
            demo.replay(macro)

    async def screenshot(self, scope: str, token: str) -> bytes:
        """确认演示在前台后返回截图，并在回显前再次核验。"""
        async with self._lease(scope, token):
            state = await self._state()
            self._focus.require(scope, token, Mode.ANDROID, touch=False)
            data = await self._call("exec-out", "screencap", "-p")
            await self._verify(state)
            self._focus.require(scope, token, Mode.ANDROID, touch=False)
            if not data.startswith(b"\x89PNG"):
                raise FocusDenied("模拟器截图格式无效")
            return data

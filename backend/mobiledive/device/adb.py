"""Generic ADB device backend (arm64 Debian host connected to an Android phone)."""

from __future__ import annotations

import shlex
import subprocess
import time
from typing import Any

from ..config import DeviceConfig
from ..imageutil import png_size
from ..types import Frame
from .base import Device, DeviceError

KEYCODES = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "recents": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER",
    "del": "KEYCODE_DEL",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "power": "KEYCODE_POWER",
    "wake": "KEYCODE_WAKEUP",
    "notification": "KEYCODE_NOTIFICATION",
}


class AdbDevice(Device):
    name = "adb"
    desc = "通过 adb 控制 Android 手机（USB 或无线调试）"
    supports_elements = False
    supported_keys = (
        "back", "home", "recents", "enter", "del",
        "wake", "power", "volume_up", "volume_down", "notification",
    )

    def __init__(self, cfg: DeviceConfig):
        super().__init__()
        self.cfg = cfg
        self.adb = cfg.adb_bin or "adb"
        self.serial = cfg.adb_serial or ""
        self._size: tuple[int, int] | None = None

    # -- low level --------------------------------------------------------
    def _base(self) -> list[str]:
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def _run(self, args: list[str], binary: bool = False, timeout: float = 25.0):
        try:
            proc = subprocess.run(self._base() + args, capture_output=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise DeviceError(f"找不到 adb 可执行文件: {self.adb}（请安装 android-tools-adb 或 adb）") from exc
        except subprocess.TimeoutExpired as exc:
            raise DeviceError("adb 命令超时") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise DeviceError(f"adb 失败（{proc.returncode}）: {err[:300]}")
        return proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")

    def _shell(self, *args: str, timeout: float = 25.0) -> str:
        return str(self._run(["shell", *args], timeout=timeout))

    # -- Device API -------------------------------------------------------
    def status(self) -> dict[str, Any]:
        try:
            state = str(self._run(["get-state"], timeout=10)).strip()
        except DeviceError as exc:
            return {"ready": False, "backend": "adb", "reason": str(exc)}
        if state != "device":
            return {"ready": False, "backend": "adb", "reason": f"adb 状态为 {state or '未知'}"}
        try:
            w, h = self._screen_size()
        except DeviceError as exc:
            return {"ready": False, "backend": "adb", "reason": str(exc)}
        return {"ready": True, "backend": "adb", "width": w, "height": h, "activity": "", "reason": ""}

    def _screen_size(self) -> tuple[int, int]:
        if self._size is not None:
            return self._size
        out = self._shell("wm", "size")
        override = None
        physical = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("Override size:"):
                override = line.split(":", 1)[1].strip()
            elif line.startswith("Physical size:"):
                physical = line.split(":", 1)[1].strip()
        value = override or physical or ""
        try:
            w, h = value.lower().split("x")
            self._size = (int(w), int(h))
            return self._size
        except Exception as exc:
            raise DeviceError(f"无法解析屏幕尺寸: {out.strip()[:120]}") from exc

    def capture(self) -> Frame:
        png = self._run(["exec-out", "screencap", "-p"], binary=True, timeout=30.0)
        if not isinstance(png, (bytes, bytearray)) or len(png) < 33:
            raise DeviceError("adb screencap 返回空数据")
        png = bytes(png)
        try:
            w, h = png_size(png)
        except ValueError as exc:
            raise DeviceError("adb screencap 返回的不是有效 PNG") from exc
        self._size = (w, h)
        frame = Frame(png=png, width=w, height=h, activity="", backend="adb")
        return self._mark_frame(frame)

    def tap(self, x: int, y: int) -> None:
        self._shell("input", "tap", str(int(x)), str(int(y)))

    def swipe(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self._shell("input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), "300")

    def type_text(self, text: str) -> None:
        if any(ch in text for ch in ("\n", "\r")):
            raise DeviceError("type_text 只支持单行文字")
        if all(32 <= ord(ch) < 127 for ch in text):
            escaped = shlex.quote(text.replace(" ", "%s"))
            self._shell(f"input text {escaped}")
            return
        # Unicode: ADBKeyboard broadcast (https://github.com/senzhk/ADBKeyBoard).
        escaped = shlex.quote(text)
        self._shell(f"am broadcast -a ADB_INPUT_TEXT --es msg {escaped}")
        time.sleep(0.15)

    def press_key(self, key: str) -> None:
        code = KEYCODES.get(key)
        if code is None:
            raise DeviceError(f"adb 后端不支持按键 {key}")
        self._shell("input", "keyevent", code)

    def open_app(self, package: str) -> None:
        out = self._shell("monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")
        if "No activities found" in out or "aborted" in out.lower():
            raise DeviceError(f"手机上没有找到可启动的应用 {package}")

    def wake(self) -> None:
        try:
            self._shell("input", "keyevent", "KEYCODE_WAKEUP")
        except DeviceError:
            pass
"""Device backend interface shared by scrcpy, adb and mock backends."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from typing import Any

from ..types import Action, Element, Frame, norm_to_px


class DeviceError(RuntimeError):
    """A device operation failed or could not be verified."""


class Device(ABC):
    name = "base"
    desc = ""
    supports_elements = False
    supported_keys: tuple[str, ...] = ("back", "enter", "del")

    def __init__(self) -> None:
        self.last_frame: Frame | None = None
        self._last_png_digest: str | None = None

    # -- lifecycle --------------------------------------------------------
    @abstractmethod
    def status(self) -> dict[str, Any]:
        """Return at least {'ready': bool, ...}."""

    @abstractmethod
    def capture(self) -> Frame:
        """Grab the latest screen frame (sets self.last_frame via _mark_frame)."""

    def close(self) -> None:  # pragma: no cover - trivial
        return None

    def wait_for_frame(self, frame_id: str | None, timeout: float = 1.0) -> bool:
        """Wait for a frame newer than ``frame_id`` if the backend supports it.

        Returns True when a newer frame arrived, False when the caller should
        fall back to its normal post-action delay.
        """
        return False

    def describe(self) -> str:
        return self.desc or self.name

    # -- primitives -------------------------------------------------------
    @abstractmethod
    def tap(self, x: int, y: int) -> None: ...

    def swipe(self, x1: int, y1: int, x2: int, y2: int) -> None:
        raise DeviceError(f"{self.name} 后端不支持滑动")

    def type_text(self, text: str) -> None:
        raise DeviceError(f"{self.name} 后端不支持输入文字")

    def press_key(self, key: str) -> None:
        raise DeviceError(f"{self.name} 后端不支持按键 {key}")

    def open_app(self, package: str) -> None:
        raise DeviceError(f"{self.name} 后端不支持按包名打开应用")

    def tap_element(self, element: Element) -> None:
        self.tap(*element.center)

    # -- helpers ----------------------------------------------------------
    def _mark_frame(self, frame: Frame) -> Frame:
        digest = hashlib.sha1(frame.png).hexdigest()
        frame.changed = digest != self._last_png_digest
        self._last_png_digest = digest
        self.last_frame = frame
        return frame

    def execute(self, action: Action) -> str:
        """Execute one device action and return a short human-readable result."""
        frame = self.last_frame or self.capture()
        name = action.name
        a = action.args
        if name == "tap":
            px = norm_to_px(int(a["x"]), frame.width)
            py = norm_to_px(int(a["y"]), frame.height)
            self.tap(px, py)
            return f"已点击像素 ({px}, {py})"
        if name == "tap_element":
            target = str(a.get("element", ""))
            element = next((e for e in frame.elements if e.id == target), None)
            if element is None:
                raise DeviceError(f"当前屏幕没有元素 {target}，请重新观察后再试")
            self.tap_element(element)
            return f"已点击元素 {element.id}「{element.text[:24]}」"
        if name == "swipe":
            x1 = norm_to_px(int(a["x1"]), frame.width)
            y1 = norm_to_px(int(a["y1"]), frame.height)
            x2 = norm_to_px(int(a["x2"]), frame.width)
            y2 = norm_to_px(int(a["y2"]), frame.height)
            self.swipe(x1, y1, x2, y2)
            return f"已从 ({x1}, {y1}) 滑动到 ({x2}, {y2})"
        if name == "type_text":
            self.type_text(str(a["text"]))
            return "已输入文字"
        if name == "press_key":
            key = str(a["key"])
            self.press_key(key)
            return f"已按下 {key}"
        if name == "open_app":
            package = str(a["package"])
            self.open_app(package)
            return f"已打开 {package}"
        raise DeviceError(f"设备无法执行动作: {name}")
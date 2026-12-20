"""Mock phone: a small pure-Python virtual screen used by `mobiledive demo` and tests."""

from __future__ import annotations

import hashlib
import struct
import time
import zlib
from typing import Any

from ..types import Element, Frame
from .base import Device, DeviceError

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def encode_png(width: int, height: int, rects: list[tuple[int, int, int, int, tuple[int, int, int]]], bg: tuple[int, int, int]) -> bytes:
    """Encode an RGB PNG made of a solid background plus filled rectangles."""
    row_bg = bytes(bg) * width
    rows = bytearray()
    by_top: dict[int, list[tuple[int, int, int, int, tuple[int, int, int]]]] = {}
    for rect in rects:
        l, t, r, b, color = rect
        l, r = max(0, min(width, l)), max(0, min(width, r))
        t, b = max(0, min(height, t)), max(0, min(height, b))
        if r <= l or b <= t:
            continue
        for y in range(t, b):
            by_top.setdefault(y, []).append((l, r, color))
    for y in range(height):
        rows.append(0)  # filter type: None
        row = bytearray(row_bg)
        for l, r, color in by_top.get(y, ()):
            row[l * 3 : r * 3] = bytes(color) * (r - l)
        rows.extend(row)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b"")


HOME_ELEMENTS = [
    ("e1", "设置", (90, 300, 330, 540)),
    ("e2", "计算器", (350, 300, 590, 540)),
    ("e3", "微信", (610, 300, 850, 540)),
    ("e4", "浏览器", (90, 600, 330, 840)),
    ("e5", "搜索", (100, 1320, 800, 1440)),
]


def _calc_elements(display_text: str) -> list[tuple[str, str, tuple[int, int, int, int]]]:
    return [
        ("e10", display_text, (100, 300, 800, 460)),
        ("e11", "1", (100, 640, 300, 880)),
        ("e12", "2", (350, 640, 550, 880)),
        ("e13", "×", (600, 640, 800, 880)),
        ("e14", "4", (100, 930, 300, 1170)),
        ("e15", "0", (350, 930, 550, 1170)),
        ("e16", "+", (600, 930, 800, 1170)),
        ("e17", "=", (100, 1220, 300, 1460)),
        ("e18", "清除", (350, 1220, 800, 1460)),
    ]


class MockDevice(Device):
    name = "mock"
    desc = "虚拟手机屏幕（离线演示/测试，不连接真实设备）"
    supports_elements = True
    supported_keys = ("back", "enter", "del", "home", "recents")

    def __init__(self, size: str = "900x1600"):
        super().__init__()
        try:
            w, h = size.lower().split("x")
            self.width, self.height = int(w), int(h)
        except Exception as exc:
            raise DeviceError(f"mock_size 格式应为 宽x高，例如 900x1600（收到 {size!r}）") from exc
        self.screen = "home"
        self.display_text = "显示: 0"
        self.expression = ""
        self.actions: list[tuple[str, dict[str, Any]]] = []
        self._highlight: tuple[int, int] | None = None
        self._seq = 0
        self._elements: list[Element] = self._build_elements()

    # -- state ------------------------------------------------------------
    def _build_elements(self) -> list[Element]:
        raw = HOME_ELEMENTS if self.screen == "home" else _calc_elements(self.display_text)
        return [Element(id=i, text=t, bounds=b) for i, t, b in raw]

    def _set_screen(self, screen: str) -> None:
        self.screen = screen
        if screen == "calculator":
            self.expression = ""
            self.display_text = "显示: 0"
        self._elements = self._build_elements()

    def _calculator_press(self, text: str) -> None:
        if text == "清除":
            self.expression = ""
            self.display_text = "显示: 0"
        elif text == "=":
            try:
                self.display_text = "显示: " + self._evaluate(self.expression)
            except Exception:
                self.display_text = "显示: 错误"
        elif text in ("0", "1", "2", "4", "+", "×"):
            self.expression += "*" if text == "×" else text
            shown = self.expression.replace("*", "×") or "0"
            self.display_text = f"显示: {shown}"
        self._elements = self._build_elements()

    @staticmethod
    def _evaluate(expression: str) -> str:
        if not expression:
            return "0"
        # Tiny left-to-right evaluator supporting integers, + and *.
        import re

        tokens = re.findall(r"\d+|[+*]", expression)
        if not tokens:
            return "0"
        total = int(tokens[0])
        i = 1
        while i + 1 < len(tokens):
            op, num = tokens[i], int(tokens[i + 1])
            total = total + num if op == "+" else total * num
            i += 2
        return str(total)

    # -- Device API -------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "ready": True,
            "backend": "mock",
            "width": self.width,
            "height": self.height,
            "activity": f"com.mock/{self.screen}",
            "reason": "",
        }

    def capture(self) -> Frame:
        self._seq += 1
        bg = (24, 28, 38)
        rects: list[tuple[int, int, int, int, tuple[int, int, int]]] = []
        if self.screen == "home":
            colors = [(64, 120, 220), (230, 140, 40), (40, 180, 100), (150, 90, 220), (70, 80, 100)]
            for (_, _, bounds), color in zip(HOME_ELEMENTS, colors):
                rects.append((*bounds, color))
        else:
            rects.append((100, 300, 800, 460, (20, 70, 55)))
            for el in self._elements[1:]:
                color = (90, 98, 112) if el.text != "=" else (230, 140, 40)
                rects.append((*el.bounds, color))
            # Encode the display value into a small color patch so frames differ.
            digest = hashlib.sha1(self.display_text.encode("utf-8")).digest()
            rects.append((700, 340, 780, 420, (digest[0], digest[1], digest[2])))
        if self._highlight is not None:
            hx, hy = self._highlight
            rects.append((max(0, hx - 12), max(0, hy - 12), min(self.width, hx + 12), min(self.height, hy + 12), (255, 255, 255)))
        png = encode_png(self.width, self.height, rects, bg)
        frame = Frame(
            png=png,
            width=self.width,
            height=self.height,
            elements=list(self._elements),
            activity=f"com.mock/{self.screen}",
            backend="mock",
            frame_id=str(self._seq),
            captured_at=time.time(),
        )
        return self._mark_frame(frame)

    def _record(self, name: str, **args: Any) -> None:
        self.actions.append((name, args))

    def tap(self, x: int, y: int) -> None:
        self._highlight = (x, y)
        hit = next((e for e in self._elements if e.bounds[0] <= x <= e.bounds[2] and e.bounds[1] <= y <= e.bounds[3]), None)
        self._record("tap", x=x, y=y, target=hit.text if hit else None)
        if hit is None:
            return
        if self.screen == "home":
            if hit.text == "计算器":
                self._set_screen("calculator")
            elif hit.text == "设置":
                self._record("noop", note="mock 设置页未实现")
        elif self.screen == "calculator":
            self._calculator_press(hit.text)

    def swipe(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self._highlight = None
        self._record("swipe", x1=x1, y1=y1, x2=x2, y2=y2)

    def type_text(self, text: str) -> None:
        self._record("type_text", text=text)
        if self.screen == "calculator":
            for ch in text:
                if ch in "0124":
                    self._calculator_press(ch)
                elif ch == "*":
                    self._calculator_press("×")
                elif ch == "+":
                    self._calculator_press("+")

    def press_key(self, key: str) -> None:
        self._record("press_key", key=key)
        if key in ("back", "home") and self.screen != "home":
            self._set_screen("home")

    def open_app(self, package: str) -> None:
        self._record("open_app", package=package)
        known = {
            "com.android.calculator2": "calculator",
            "com.android.settings": "home",
            "com.tencent.mm": "home",
        }
        if package not in known:
            raise DeviceError(f"mock 设备不认识包名 {package}")
        self._set_screen(known[package])
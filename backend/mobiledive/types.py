"""Shared data structures for mobiledive."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


def norm_to_px(value: int, size: int) -> int:
    """Map a 0-1000 normalized coordinate to a device pixel coordinate."""
    if size <= 0:
        return 0
    px = int(round(value * size / 1000.0))
    return max(0, min(size - 1, px))


def px_to_norm(value: int, size: int) -> int:
    if size <= 0:
        return 0
    return max(0, min(1000, int(round(value * 1000.0 / size))))


@dataclass
class Element:
    """One optional text region returned by a device backend (e.g. mock screen)."""

    id: str
    text: str
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)  # left, top, right, bottom (px)

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.bounds
        return (left + right) // 2, (top + bottom) // 2

    def center_norm(self, width: int, height: int) -> tuple[int, int]:
        cx, cy = self.center
        return px_to_norm(cx, width), px_to_norm(cy, height)

    def contains_norm_point(self, x: int, y: int, width: int, height: int, margin_px: int = 20) -> bool:
        left, top, right, bottom = self.bounds
        px, py = norm_to_px(x, width), norm_to_px(y, height)
        return (left - margin_px) <= px <= (right + margin_px) and (top - margin_px) <= py <= (bottom + margin_px)


@dataclass
class Frame:
    """A captured screen frame plus device metadata."""

    png: bytes
    width: int
    height: int
    elements: list[Element] = field(default_factory=list)
    activity: str = ""
    backend: str = ""
    frame_id: str = ""  # optional backend observation id / sequence id
    changed: bool = True
    captured_at: float = field(default_factory=time.time)


@dataclass
class Action:
    """One tool call proposed by the model."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    def describe(self) -> str:
        return describe_action(self)


def _short(value: Any, limit: int = 36) -> str:
    text = str(value).replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_action(action: Action) -> str:
    a = action.args
    name = action.name
    if name == "tap":
        base = f"tap(x={a.get('x')}, y={a.get('y')})"
    elif name == "tap_element":
        base = f"tap_element({a.get('element')})"
    elif name == "swipe":
        base = f"swipe(({a.get('x1')},{a.get('y1')}) → ({a.get('x2')},{a.get('y2')}))"
    elif name == "type_text":
        base = f'type_text("{_short(a.get("text", ""))}")'
    elif name == "press_key":
        base = f"press_key({a.get('key')})"
    elif name == "open_app":
        base = f"open_app({a.get('package')})"
    elif name == "wait":
        base = f"wait({a.get('seconds')}s)"
    elif name == "ask_user":
        base = f'ask_user("{_short(a.get("question", ""))}")'
    elif name == "done":
        base = f'done("{_short(a.get("summary", ""))}")'
    else:
        base = f"{name}({_short(a, 60)})"
    return base


@dataclass
class StepRecord:
    """One step of the agent loop, kept for prompt history and run logs."""

    index: int
    action: Action
    result: str = ""
    ok: bool = True
    timestamp: float = field(default_factory=time.time)

    def to_prompt_line(self) -> str:
        mark = "✓" if self.ok else "✗"
        text = f"{self.index}. {self.action.describe()}"
        if self.action.reason:
            text += f" — 原因: {_short(self.action.reason, 60)}"
        if self.result:
            text += f" → {mark} {_short(self.result, 120)}"
        return text


@dataclass
class BrainResult:
    action: Action | None
    text: str = ""
    usage: dict[str, Any] | None = None
    error: str = ""


@dataclass
class DecisionResult:
    """One answer from a System One decision model."""

    question_id: str
    choice: str = ""
    noul: bool | None = None
    confidence: float = 0.0
    probabilities: dict[str, float] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunResult:
    status: str  # completed | error | max_steps | interrupted
    message: str = ""
    steps: list[StepRecord] = field(default_factory=list)
"""Console UI. Kept deliberately small so it can be reused by tests via StringIO."""

from __future__ import annotations

import os
import sys
from typing import Callable, TextIO

from .types import Action

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
GREEN = "\033[32m"
RED = "\033[31m"
MAGENTA = "\033[35m"


class ConsoleUI:
    def __init__(self, stream: TextIO | None = None, input_fn: Callable[[str], str] | None = None, color: bool | None = None):
        self.stream = stream or sys.stdout
        self._input_fn = input_fn or input
        if color is None:
            color = bool(getattr(self.stream, "isatty", lambda: False)()) and not os.environ.get("NO_COLOR")
        self.color = color
        self._streamed = False

    # -- low level --------------------------------------------------------
    def _c(self, code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if self.color else text

    def _line(self, text: str = "") -> None:
        print(text, file=self.stream, flush=True)

    # -- display helpers --------------------------------------------------
    def info(self, message: str) -> None:
        self._line(self._c(DIM, f"· {message}"))

    def banner(self, title: str, lines: list[str] | None = None) -> None:
        self._line(self._c(BOLD, title))
        for line in lines or []:
            self._line(self._c(DIM, f"  {line}"))

    def thinking_delta(self, delta: str) -> None:
        if not delta:
            return
        self._streamed = True
        print(self._c(CYAN, delta), end="", file=self.stream, flush=True)

    def end_stream(self, full_text: str = "") -> None:
        if self._streamed:
            self._line()
            self._streamed = False
            return
        if full_text:
            self.assistant_text(full_text)

    def assistant_text(self, text: str) -> None:
        self._line(self._c(CYAN, f"助手: {text}"))

    def action(self, action: Action) -> None:
        self._line(self._c(YELLOW, f"▶ {action.describe()}") + (self._c(DIM, f"  — {action.reason}") if action.reason else ""))

    def result(self, text: str, ok: bool = True) -> None:
        mark = self._c(GREEN, "  ✓ ") if ok else self._c(RED, "  ✗ ")
        self._line(mark + text)

    def hud(self, line: str) -> None:
        self._line(self._c(MAGENTA, "⏱ " + line))

    def warn(self, message: str) -> None:
        self._line(self._c(RED, f"! {message}"))

    def finish(self, summary: str, status: str = "completed") -> None:
        if status == "completed":
            self._line(self._c(GREEN + BOLD, f"✔ 完成：{summary}"))
        else:
            self._line(self._c(RED + BOLD, f"✘ {status}：{summary}"))

    # -- input ------------------------------------------------------------
    def ask(self, prompt: str) -> str:
        try:
            return self._input_fn(prompt)
        except (EOFError, KeyboardInterrupt):
            return ""

    def show_confirm(self, question: str) -> None:
        self._line(self._c(YELLOW + BOLD, f"⚠ 敏感操作确认：{question}"))

    def read_confirm(self) -> bool:
        try:
            answer = self._input_fn("确认执行？[y/N] ")
        except (EOFError, KeyboardInterrupt):
            return False
        text = answer.strip().lower()
        return text in {"y", "yes", "是", "确认", "确定", "执行", "ok", "好"}

    def confirm(self, question: str) -> bool:
        self.show_confirm(question)
        return self.read_confirm()
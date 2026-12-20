"""Scripted brain for the offline demo and unit tests."""

from __future__ import annotations

from typing import Any, Callable

from ..types import Action, BrainResult
from .base import Brain


class ScriptedBrain(Brain):
    name = "mock"

    def __init__(self, actions: list[Any] | None = None, final_summary: str = "任务完成"):
        self.queue: list[Any] = list(actions or [])
        self.final_summary = final_summary

    def decide(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None] | None = None,
    ) -> BrainResult:
        item: Any
        if self.queue:
            item = self.queue.pop(0)
        else:
            item = Action("done", {"summary": self.final_summary})
        if callable(item):
            item = item(messages)
        if isinstance(item, BrainResult):
            return item
        if isinstance(item, Action):
            return BrainResult(action=item)
        if isinstance(item, str):
            if on_text:
                on_text(item)
            return BrainResult(action=None, text=item)
        raise TypeError(f"ScriptedBrain 不支持的动作类型: {type(item)!r}")
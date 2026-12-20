"""Brain provider interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Iterator

from ..types import BrainResult


class BrainError(RuntimeError):
    """Model request failed (network, HTTP error, missing key, bad response)."""


class Brain(ABC):
    name = "base"

    @abstractmethod
    def decide(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None] | None = None,
    ) -> BrainResult:
        """Ask the model for the next action given the conversation so far."""

    def stream_decide(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None] | None = None,
    ) -> Iterator[BrainResult]:
        """Yield actions as soon as their streamed arguments are complete.

        The default implementation is non-streaming: it simply yields the one
        result returned by :meth:`decide` so scripted and mock brains work as-is.
        """
        yield self.decide(messages, tools, on_text=on_text)
"""Brain providers."""

from .base import Brain, BrainError
from .mock import ScriptedBrain
from .openai_compat import OpenAIBrain
from .systemone import DecisionError, SystemOneClient

__all__ = ["Brain", "BrainError", "DecisionError", "OpenAIBrain", "ScriptedBrain", "SystemOneClient", "create_brain"]


def create_brain(cfg) -> Brain:
    provider = (cfg.provider or "openai").strip().lower()
    if provider in ("openai", "openai_compat", "openai-compatible", "openai_compatible"):
        return OpenAIBrain(cfg)
    if provider == "mock":
        return ScriptedBrain()
    raise BrainError(f"未知的 brain.provider: {cfg.provider}（可用: openai / mock）")


def create_decision_client(cfg) -> SystemOneClient:
    return SystemOneClient(cfg)
"""hook-gauntlet: test agent hooks (Claude Code, Codex CLI, Gemini CLI, Freehand) against real history, mutated attacks and their previous version."""

from __future__ import annotations

__version__ = "0.4.2"

from .model import Hook, HookResult, Outcome, ToolCall, Verdict

__all__ = ["Hook", "HookResult", "Outcome", "ToolCall", "Verdict", "__version__"]

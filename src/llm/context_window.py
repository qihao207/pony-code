"""Shared window lookup for history and Skill metadata budgets."""
import os


def context_window_size(model: str = "") -> int:
    configured = os.environ.get("PONY_CONTEXT_WINDOW")
    if configured is not None:
        try:
            value = int(configured)
        except ValueError:
            raise ValueError("PONY_CONTEXT_WINDOW must be a positive integer") from None
        if value <= 0:
            raise ValueError("PONY_CONTEXT_WINDOW must be a positive integer")
        return value
    name = model.lower()
    if "opus" in name or "claude" in name:
        return 200_000
    if "deepseek-v4" in name:
        return 1_000_000
    if "deepseek-chat" in name:
        return 500_072
    if "gpt" in name:
        return 128_000
    if any(q in name for q in ("qwen", "qwq")):
        return 262_144
    return 100_000

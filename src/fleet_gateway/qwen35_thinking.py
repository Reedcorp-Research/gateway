"""Map Keklick reasoning effort to the fields Qwen3.5-9B actually honors.

The chat template reads ``chat_template_kwargs.enable_thinking``. It does not
implement ``reasoning_effort``. This binary caps the think block with
``reasoning_budget_tokens``. A true ``enable_thinking`` kwarg overwrites
``reasoning_effort: none``, so the kwarg is always rewritten here.
"""

from __future__ import annotations

from typing import Any

QWEN35_ID = "qwen3.5-9b-exp"

BUDGETS = {
    "none": 0,
    "low": 512,
    "medium": 2048,
    "high": 4096,
}

BUDGET_MESSAGE = "Thinking budget reached. Stop internal reasoning, close the think block, and give the best answer you can with what you have."

READ_TIMEOUT_SECONDS = 180.0


def apply_qwen35_thinking(payload: dict[str, Any], *, force: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Return (payload, audit reasons). Absent effort is not rewritten."""
    if payload.get("model") != QWEN35_ID and not force:
        return payload, []
    if "reasoning_effort" not in payload:
        return payload, []
    effort = payload.get("reasoning_effort")
    known = isinstance(effort, str) and effort.strip().lower() in BUDGETS
    if not known:
        return payload, ["reasoning_effort_ignored"]
    out = dict(payload)
    profile = effort.strip().lower()
    enable = out.get("enable_thinking")
    if enable is False:
        profile = "none"
    thinking = profile != "none"
    raw_kwargs = out.get("chat_template_kwargs")
    kwargs = dict(raw_kwargs) if isinstance(raw_kwargs, dict) else {}
    kwargs["enable_thinking"] = thinking
    kwargs["truncate_history_thinking"] = True
    out["chat_template_kwargs"] = kwargs
    out["enable_thinking"] = thinking
    out["reasoning_budget_tokens"] = BUDGETS[profile]
    out["reasoning_budget_message"] = BUDGET_MESSAGE
    out.pop("reasoning_effort", None)
    return out, []

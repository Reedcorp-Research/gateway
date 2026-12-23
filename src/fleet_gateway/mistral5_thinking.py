"""Thinking-budget mapper for Mistral 5 (NemoChonk) served by 1CatRT.

1CatRT enforces a reasoning budget by masking the reasoning-terminator token,
so the only thing the gateway has to do is put one positive integer on the
wire as ``thinking_token_budget``.  Unlike the Qwen4/Qwen3.5 adapters it does
not read ``chat_template_kwargs`` and it has no off switch: measured on the
live deployment, ``enable_thinking: false``, ``thinking_budget: 0`` and
``reasoning_effort: "none"`` all still emit ~2,900 reasoning characters.

Consequently this mapper never raises.  An unknown or absent effort level
falls back to the default level rather than returning a 400, because the
client side has no way to discover the valid set.
"""

from __future__ import annotations

from typing import Any

#: Effort level -> reasoning token budget.  "none"/"off" are deliberately the
#: smallest positive budget, not zero, because zero is not honoured.
BUDGETS: dict[str, int] = {
    "none": 4,
    "off": 4,
    "low": 64,
    "medium": 256,
    "high": 1024,
    "xhigh": 2048,
}

DEFAULT_LEVEL = "medium"

#: Keys that must not reach 1CatRT.  ``thinking_token_budget`` and its aliases
#: are dropped too so a client value cannot merge with or override ours.
_STRIP = (
    "enable_thinking",
    "chat_template_kwargs",
    "reasoning_budget_tokens",
    "reasoning_budget_message",
    "reasoning_effort",
    "thinking",
    "thinking_budget",
    "max_thinking_tokens",
    "thinking_token_budget",
)


def apply_mistral5_thinking(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a payload carrying exactly one ``thinking_token_budget`` value."""
    out = dict(payload)

    raw = out.get("reasoning_effort")
    level = raw.strip().lower() if isinstance(raw, str) else ""
    if level not in BUDGETS:
        level = DEFAULT_LEVEL

    for key in _STRIP:
        out.pop(key, None)

    out["thinking_token_budget"] = BUDGETS[level]
    return out, [f"mistral5_thinking_budget:{level}={BUDGETS[level]}"]

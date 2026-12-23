"""Map picker reasoning effort onto the Qwen4 encoder fields.

1Cat copies a top-level ``reasoning_effort`` over ``chat_template_kwargs``.
The encoder only accepts ``off``, ``low``, ``high``, and ``xhigh`` inside
that object. This translation writes those two kwargs and deletes the
top-level field so the copy cannot put ``none`` or ``medium`` back.
"""

from __future__ import annotations

from typing import Any

from .errors import GatewayError

_OFF = frozenset({"none", "off", "false", "disabled"})
_LEVELS = {
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}


def apply_qwen4_thinking(
    payload: dict[str, Any], model_id: str
) -> tuple[dict[str, Any], list[str]]:
    """Return (payload, audit reasons). Unknown effort is 400."""
    out = dict(payload)
    raw = out.get("reasoning_effort")
    selected = raw is not None and not (isinstance(raw, str) and raw.strip() == "")
    if selected:
        if not isinstance(raw, str):
            raise _unsupported(raw, model_id)
        effort = raw.strip().lower()
        if effort in _OFF:
            enable, level = False, "off"
        elif effort in _LEVELS:
            enable, level = True, _LEVELS[effort]
        else:
            raise _unsupported(raw, model_id)
    else:
        enable = out.get("enable_thinking") is not False
        level = "high" if enable else "off"
    raw_kwargs = out.get("chat_template_kwargs")
    kwargs = dict(raw_kwargs) if isinstance(raw_kwargs, dict) else {}
    kwargs["enable_thinking"] = enable
    kwargs["reasoning_effort"] = level
    out["chat_template_kwargs"] = kwargs
    out.pop("reasoning_effort", None)
    out.pop("enable_thinking", None)
    out.pop("thinking_token_budget", None)
    out.pop("thinking_budget", None)
    return out, [f"qwen4_reasoning:{level}"]


def _unsupported(value: object, model_id: str) -> GatewayError:
    return GatewayError(
        400,
        "unsupported_reasoning_effort",
        f"unsupported reasoning_effort: {value!r}",
        model_id,
    )

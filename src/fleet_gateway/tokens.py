"""Prompt text and completion text token counts from an OpenAI usage object."""

from __future__ import annotations

from typing import Any


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 0:
        return None
    return number


def text_token_counts(usage: Any) -> tuple[int, int, bool]:
    """Return prompt text, completion text, and whether a detail field was inconsistent.

    Cached prompt tokens and reasoning completion tokens are subtracted only when
    the detail is present and does not exceed the parent count. A missing detail
    leaves the parent count as the text count. No character estimate.
    """
    if not isinstance(usage, dict):
        return 0, 0, False
    prompt = _count(usage.get("prompt_tokens"))
    completion = _count(usage.get("completion_tokens"))
    inconsistent = prompt is None or completion is None
    prompt = prompt or 0
    completion = completion or 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and "cached_tokens" in details:
        cached = _count(details.get("cached_tokens"))
        if cached is None or cached > prompt:
            inconsistent = True
        else:
            prompt -= cached
    details = usage.get("completion_tokens_details")
    if isinstance(details, dict) and "reasoning_tokens" in details:
        reasoning = _count(details.get("reasoning_tokens"))
        if reasoning is None or reasoning > completion:
            inconsistent = True
        else:
            completion -= reasoning
    return prompt, completion, inconsistent


def priced_token_counts(usage: Any) -> tuple[int, int, int, bool]:
    """Return uncached prompt text, cached prompt tokens, billed completion, and inconsistency.

    Billed completion keeps reasoning tokens. Cached prompt tokens are counted
    on their own so a comparison can use the developer's cached rate.
    """
    prompt, completion, inconsistent = text_token_counts(usage)
    if not isinstance(usage, dict):
        return prompt, 0, completion, inconsistent
    cached = 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and "cached_tokens" in details:
        parsed = _count(details.get("cached_tokens"))
        if parsed is not None and parsed <= int(usage.get("prompt_tokens") or 0):
            cached = parsed
    billed = completion
    details = usage.get("completion_tokens_details")
    if isinstance(details, dict) and "reasoning_tokens" in details:
        parsed = _count(details.get("reasoning_tokens"))
        parent = _count(usage.get("completion_tokens"))
        if parsed is not None and parent is not None and parsed <= parent:
            billed = parent
    return prompt, cached, billed, inconsistent


def empty_token_bucket() -> dict[str, int]:
    return {
        "prompt_text_tokens": 0,
        "cached_prompt_tokens": 0,
        "completion_text_tokens": 0,
        "completion_billed_tokens": 0,
        "requests": 0,
        "requests_with_usage": 0,
        "requests_missing_usage": 0,
    }

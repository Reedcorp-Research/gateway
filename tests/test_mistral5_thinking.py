"""Tests for the Mistral 5 (NemoChonk / 1CatRT) thinking-budget mapper."""

from __future__ import annotations

import pytest

from fleet_gateway.mistral5_thinking import (
    BUDGETS,
    DEFAULT_LEVEL,
    apply_mistral5_thinking,
)


def test_absent_effort_defaults_to_medium():
    body, reasons = apply_mistral5_thinking({"model": "nemochonk-nano-95b-a7b"})
    assert body["thinking_token_budget"] == BUDGETS[DEFAULT_LEVEL]
    assert body["thinking_token_budget"] == 256
    assert reasons == ["mistral5_thinking_budget:medium=256"]


@pytest.mark.parametrize("level", sorted(BUDGETS))
def test_known_level_maps_to_budget(level: str):
    body, reasons = apply_mistral5_thinking({"reasoning_effort": level})
    assert body["thinking_token_budget"] == BUDGETS[level]
    assert reasons == [f"mistral5_thinking_budget:{level}={BUDGETS[level]}"]


@pytest.mark.parametrize("raw", ["max", "ultra", "", 7, None])
def test_unknown_level_falls_back_without_raising(raw):
    body, reasons = apply_mistral5_thinking({"reasoning_effort": raw})
    assert body["thinking_token_budget"] == 256
    assert reasons == ["mistral5_thinking_budget:medium=256"]


@pytest.mark.parametrize("raw", [" HIGH ", "High", "  low"])
def test_level_is_normalized(raw):
    body, _ = apply_mistral5_thinking({"reasoning_effort": raw})
    assert body["thinking_token_budget"] == BUDGETS[raw.strip().lower()]


def test_no_off_switch_is_emitted():
    for level in ("none", "off"):
        body, _ = apply_mistral5_thinking({"reasoning_effort": level})
        assert body["thinking_token_budget"] > 0


def test_client_controls_are_stripped_not_merged():
    body, _ = apply_mistral5_thinking(
        {
            "reasoning_effort": "low",
            "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": True},
            "thinking_budget": 999,
            "max_thinking_tokens": 999,
            "thinking": {"type": "enabled", "budget_tokens": 999},
            "reasoning_budget_tokens": 999,
            "reasoning_budget_message": "think hard",
        }
    )
    for key in (
        "enable_thinking",
        "chat_template_kwargs",
        "thinking_budget",
        "max_thinking_tokens",
        "thinking",
        "reasoning_budget_tokens",
        "reasoning_budget_message",
    ):
        assert key not in body
    assert body["thinking_token_budget"] == 64
    assert "reasoning_effort" not in body


def test_exactly_one_budget_field_survives():
    body, _ = apply_mistral5_thinking({"reasoning_effort": "high"})
    budget_keys = [k for k in body if "budget" in k]
    assert budget_keys == ["thinking_token_budget"]


def test_input_payload_is_not_mutated():
    original = {"reasoning_effort": "xhigh", "thinking_budget": 5}
    snapshot = dict(original)
    apply_mistral5_thinking(original)
    assert original == snapshot


def test_unrelated_fields_pass_through():
    body, _ = apply_mistral5_thinking(
        {"model": "nemochonk-nano-95b-a7b", "messages": [], "temperature": 0}
    )
    assert body["model"] == "nemochonk-nano-95b-a7b"
    assert body["messages"] == []
    assert body["temperature"] == 0

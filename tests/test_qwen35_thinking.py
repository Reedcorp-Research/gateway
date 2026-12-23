"""Qwen3.5 effort mapping must survive a stale thinking kwarg."""

from fleet_gateway.qwen35_thinking import apply_qwen35_thinking


def test_off_overwrites_a_stale_thinking_kwarg() -> None:
    body, _reasons = apply_qwen35_thinking(
        {
            "model": "qwen3.5-9b-exp",
            "reasoning_effort": "none",
            "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": True},
        }
    )
    assert body["chat_template_kwargs"]["enable_thinking"] is False
    assert body["reasoning_budget_tokens"] == 0
    assert "reasoning_effort" not in body


def test_efforts_map_to_budgets() -> None:
    for effort, budget in (("low", 512), ("medium", 2048), ("high", 4096)):
        body, reasons = apply_qwen35_thinking({"model": "qwen3.5-9b-exp", "reasoning_effort": effort})
        assert body["chat_template_kwargs"]["enable_thinking"] is True
        assert body["chat_template_kwargs"]["truncate_history_thinking"] is True
        assert body["reasoning_budget_tokens"] == budget
        assert "reasoning_effort" not in body


def test_omitted_effort_is_not_rewritten() -> None:
    body = {"model": "qwen3.5-9b-exp"}
    out, reasons = apply_qwen35_thinking(body)
    assert out is body
    assert reasons == []
    assert "reasoning_budget_tokens" not in out

def test_other_models_are_unchanged() -> None:
    body = {"model": "qwen4-35b-compute-4", "reasoning_effort": "high"}
    assert apply_qwen35_thinking(body)[0] is body

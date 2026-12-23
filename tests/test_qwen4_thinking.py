import pytest

from fleet_gateway.errors import GatewayError
from fleet_gateway.qwen4_thinking import apply_qwen4_thinking


def _kwargs(body: dict) -> dict:
    return body["chat_template_kwargs"]


def test_absent_defaults_to_high() -> None:
    body, reasons = apply_qwen4_thinking(
        {"model": "qwen4-35b-a3b-ud-q4_k_xl"}, "qwen4-35b-a3b-ud-q4_k_xl"
    )
    assert _kwargs(body) == {"enable_thinking": True, "reasoning_effort": "high"}
    assert "reasoning_effort" not in body
    assert reasons == ["qwen4_reasoning:high"]


def test_absent_with_thinking_false_is_off() -> None:
    body, _reasons = apply_qwen4_thinking(
        {"enable_thinking": False}, "qwen4-35b-compute-4"
    )
    assert _kwargs(body) == {"enable_thinking": False, "reasoning_effort": "off"}
    assert "enable_thinking" not in body


@pytest.mark.parametrize(
    ("incoming", "level"),
    [
        ("none", "off"),
        ("off", "off"),
        ("false", "off"),
        ("disabled", "off"),
        ("low", "low"),
        ("medium", "high"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "xhigh"),
        (" HIGH ", "high"),
    ],
)
def test_picker_map(incoming: str, level: str) -> None:
    body, _reasons = apply_qwen4_thinking(
        {
            "reasoning_effort": incoming,
            "enable_thinking": False,
            "thinking_token_budget": 128,
            "thinking_budget": 64,
            "chat_template_kwargs": {"keep": True},
        },
        "qwen4-35b-compute-5",
    )
    assert body["chat_template_kwargs"]["reasoning_effort"] == level
    assert body["chat_template_kwargs"]["enable_thinking"] is (level != "off")
    assert body["chat_template_kwargs"]["keep"] is True
    assert "reasoning_effort" not in body
    assert "thinking_token_budget" not in body
    assert "thinking_budget" not in body


def test_unknown_effort_is_400() -> None:
    with pytest.raises(GatewayError) as caught:
        apply_qwen4_thinking({"reasoning_effort": "minimal"}, "qwen4-35b-compute-4")
    assert caught.value.status == 400
    assert caught.value.code == "unsupported_reasoning_effort"
    assert caught.value.model == "qwen4-35b-compute-4"

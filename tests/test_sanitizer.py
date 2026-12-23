"""Sanitizer tests per functional specification §3.4 (buffering, denial drop, refusal)."""

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from fleet_gateway.app import create_app
from fleet_gateway.sanitizer import SanitizedStream


def data(payload: dict) -> str:
    return f"data: {json.dumps(payload)}"


def build_client(tmp_path: Path, allowlist: list[str]) -> TestClient:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: Model\nmetadata:\n  id: m1\n  owned_by: o\nspec:\n"
        '  upstream: "http://127.0.0.1:9/v1"\n  auth:\n    mode: forwarded\n  key_file: null\n'
        f"  tool_allowlist: {allowlist}\n  skill_allowlist: []\n",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    return TestClient(app)


def test_buffers_until_arguments_parse(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    s = SanitizedStream(loaded, spec, now, client.app.state.gateway.restarted_at)

    split_name = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call1", "function": {"name": "read_"}}]}}]})
    # first chunk: partial name only → buffered, nothing emitted
    assert s.feed(split_name) == []

    rest_name = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "file"}}]}}]})
    assert s.feed(rest_name) == []

    partial_args = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"path"'}}]}}]})
    assert s.feed(partial_args) == []

    complete = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": ': "a.py"}'}}]}}]})
    # The reassembled call is held until the whole response is decided (§3.4).
    assert s.feed(complete) == []

    end = data({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    # The decision is made at the end of the response.
    assert s.feed(end) == []
    out = s.feed("data: [DONE]")
    assert len(out) == 2 and out[1] == "data: [DONE]"
    emitted = json.loads(out[0][5:])
    assert emitted["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "read_file"
    assert s.finish("tool_calls") == ("allow", [])


def test_text_done_does_not_emit_tool_calls(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    text = data({"choices": [{"delta": {"content": "pong"}, "finish_reason": None}]})
    stop = data({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    assert s.feed(text) == [text]
    assert s.feed(stop) == [stop]
    assert s.feed("data: [DONE]") == ["data: [DONE]"]
    try:
        s._emit()
    except RuntimeError:
        pass
    else:
        raise AssertionError("empty tool-call emit must fail")


def test_disallowed_call_stripped_allowed_call_kept(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    s = SanitizedStream(loaded, spec, now, client.app.state.gateway.restarted_at)

    allowed = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]}}]})
    denied = data({"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "run_in_terminal", "arguments": "{}"}}]}}]})

    assert s.feed(allowed) == []
    assert s.feed(denied) == []
    out = s.feed("data: [DONE]")
    assert len(out) == 2 and out[1] == "data: [DONE]"
    emitted = json.loads(out[0][5:])
    calls = emitted["choices"][0]["delta"]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["read_file"]
    assert emitted["choices"][0]["finish_reason"] == "tool_calls"
    d, reasons = s.finish("tool_calls")
    assert d == "allow" and reasons == ["tool_not_allowed:run_in_terminal"]


def test_only_disallowed_call_still_refuses(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    denied = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c2", "function": {"name": "run_in_terminal", "arguments": "{}"}}]}}]})
    assert s.feed(denied) == []
    assert s.feed("data: [DONE]") == s.refusal_lines() + ["data: [DONE]"]
    d, reasons = s.finish("tool_calls")
    assert d == "denied" and reasons == ["tool_not_allowed:run_in_terminal"]


def test_malformed_arguments_dropped_with_reason(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    chunk = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{bad json"}}]}}]})
    assert s.feed(chunk) == []
    d, reasons = s.finalize()
    # never log argument bytes: the reason carries only the name
    assert d == "denied" and reasons == ["malformed_arguments:read_file"]


def test_non_tool_content_passes_through(tmp_path: Path) -> None:
    client = build_client(tmp_path, [])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    text = data({"choices": [{"delta": {"content": "hello"}}]})
    thinking = data({"choices": [{"delta": {"reasoning_content": "plan"}}]})
    usage = data({"usage": {"total_tokens": 5}})
    assert s.feed(text) == [text]
    assert s.feed(thinking) == [thinking]
    assert s.feed(usage) == [usage]


def test_content_after_tool_delta_yields_while_finish_reason_stays_held(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)

    call = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]}}]})
    assert s.feed(call) == []

    thinking = data({"choices": [{"delta": {"reasoning_content": "plan"}}]})
    text = data({"choices": [{"delta": {"content": "after the call"}}]})
    assert s.feed(thinking) == [thinking]
    assert s.feed(text) == [text]

    finish = data({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    assert s.feed(finish) == []
    out = s.feed("data: [DONE]")
    assert len(out) == 2 and out[1] == "data: [DONE]"
    assert s.finish("tool_calls") == ("allow", [])


def test_denied_call_refusal_includes_done(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    denied = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c2", "function": {"name": "run_in_terminal", "arguments": "{}"}}]}}]})
    assert s.feed(denied) == []
    out = s.feed("data: [DONE]")
    assert out[-1] == "data: [DONE]"
    assert "denied by gateway policy" in out[0]


def test_non_dict_tool_delta_does_not_raise(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    chunk = data({"choices": [{"delta": {"tool_calls": ["bad"]}}]})
    out = s.feed(chunk)
    assert out == []
    out = s.feed("data: [DONE]")
    assert out[-1] == "data: [DONE]"
    decision, reasons = s.finish(None)
    assert decision == "denied"
    assert "malformed_arguments:" in reasons


def test_omitted_arguments_is_complete_and_emits_empty_object(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    call = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file"}}]}}]})
    assert s.feed(call) == []
    out = s.feed("data: [DONE]")
    assert len(out) == 2 and out[1] == "data: [DONE]"
    emitted = json.loads(out[0][5:])
    assert emitted["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] == "{}"
    d, reasons = s.finish("tool_calls")
    assert d == "allow" and reasons == []


def test_empty_string_arguments_is_complete(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    call = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": ""}}]}}]})
    assert s.feed(call) == []
    out = s.feed("data: [DONE]")
    emitted = json.loads(out[0][5:])
    assert emitted["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] == "{}"
    d, reasons = s.finish("tool_calls")
    assert d == "allow" and reasons == []


def test_string_index_coerces_to_int(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    first = data({"choices": [{"delta": {"tool_calls": [{"index": "0", "id": "c1", "function": {"name": "read_file"}}]}}]})
    assert s.feed(first) == []
    second = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"arguments": "{}"}}]}}]})
    assert s.feed(second) == []
    out = s.feed("data: [DONE]")
    assert len(out) == 2
    d, reasons = s.finish("tool_calls")
    assert d == "allow" and reasons == []


def test_denied_name_unfinished_arguments_is_tool_not_allowed(tmp_path: Path) -> None:
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    denied = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c2", "function": {"name": "run_in_terminal"}}]}}]})
    assert s.feed(denied) == []
    out = s.feed("data: [DONE]")
    assert out == s.refusal_lines() + ["data: [DONE]"]
    d, reasons = s.finish("tool_calls")
    assert d == "denied"
    assert reasons == ["tool_not_allowed:run_in_terminal"]
    assert not any("malformed" in reason for reason in reasons)


def test_feed_before_decided_returns_empty_list(tmp_path: Path) -> None:
    """Item 44: feed must never return None; every path returns a list."""
    client = build_client(tmp_path, ["read_file"])
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    s = SanitizedStream(loaded, spec, datetime.now(timezone.utc), client.app.state.gateway.restarted_at)
    # A tool-call delta before the response is decided: feed returns [] (not None).
    chunk = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]}}]})
    result = s.feed(chunk)
    assert result == []
    assert isinstance(result, list)


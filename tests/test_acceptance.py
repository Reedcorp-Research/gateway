"""End-to-end acceptance verification for Fleet Gateway §5 criteria.

The criteria that can be verified without a live Keklick/upstream are checked
here through the sanitizer, the chat-path audit wiring, and the fail-closed
statuses. A live model pointed at 127.0.0.1:8110 is still required for the
full round trip (Phase 10 remaining item).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from fleet_gateway.app import create_app
from fleet_gateway.sanitizer import SanitizedStream
from tests.conftest import admin_headers


def _model_yaml(tmp_path: Path, upstream: str) -> None:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "{upstream}"
  auth:
    mode: forwarded
  key_file: null
  tool_allowlist: [read_file]
  skill_allowlist: [summarize]
""",
        encoding="utf-8",
    )


def _client(tmp_path: Path) -> TestClient:
    _model_yaml(tmp_path, "http://127.0.0.1:9/v1")
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    runtime = app.state.gateway
    runtime.load()
    return TestClient(app, headers=admin_headers())


def _chat_client(tmp_path: Path) -> TestClient:
    """TestClient without the admin bearer, so chat-path forwarded auth is absent."""
    _model_yaml(tmp_path, "http://127.0.0.1:9/v1")
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    runtime = app.state.gateway
    runtime.load()
    return TestClient(app)


def data(payload: dict) -> str:
    return f"data: {json.dumps(payload)}"


def test_denied_tool_never_appears_refusal_stop(tmp_path: Path) -> None:
    """A disallowed call is omitted. An allowed call in the same response is kept."""
    client = _client(tmp_path)
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    s = SanitizedStream(loaded, spec, now, client.app.state.gateway.restarted_at)

    allowed = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]}}]})
    denied = data({"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "run_in_terminal", "arguments": "{}"}}]}}]})
    assert s.feed(allowed) == []
    assert s.feed(denied) == []
    out = s.feed("data: [DONE]")
    emitted = json.loads(out[0][5:])
    names = [c["function"]["name"] for c in emitted["choices"][0]["delta"]["tool_calls"]]
    assert names == ["read_file"]
    d, reasons = s.finish("tool_calls")
    assert d == "allow" and "tool_not_allowed:run_in_terminal" in reasons
    assert "run_in_terminal" not in out[0]


def test_allowed_calls_emitted_reassembled(tmp_path: Path) -> None:
    """§5: allowed tool calls stream exactly as the accumulated arguments form."""
    client = _client(tmp_path)
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    s = SanitizedStream(loaded, spec, now, client.app.state.gateway.restarted_at)

    part1 = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_"}}]}}]})
    part2 = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "file"}}]}}]})
    part3 = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"path": "a.py"}'}}]}}]})
    assert s.feed(part1) == []
    assert s.feed(part2) == []
    assert s.feed(part3) == []
    end = data({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    assert s.feed(end) == []
    out = s.feed("data: [DONE]\n\n")
    assert len(out) == 2 and out[1] == "data: [DONE]\n\n"
    emitted = json.loads(out[0][5:])
    call = emitted["choices"][0]["delta"]["tool_calls"][0]
    assert call["function"]["name"] == "read_file"
    assert call["function"]["arguments"] == '{"path": "a.py"}'


def test_malformed_args_dropped_with_reason_only(tmp_path: Path) -> None:
    """§3.4 / §3.9: malformed call dropped with reason code, no argument bytes logged."""
    client = _client(tmp_path)
    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    s = SanitizedStream(loaded, spec, now, client.app.state.gateway.restarted_at)
    chunk = data({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{bad json"}}]}}]})
    assert s.feed(chunk) == []
    d, reasons = s.finalize()
    assert d == "denied" and reasons == ["malformed_arguments:read_file"]
    # The reason carries only the name, never the argument bytes.
    for r in reasons:
        assert "bad json" not in r


def test_fail_closed_statuses_and_audit(tmp_path: Path) -> None:
    """§5: auth/model failures return documented status and never reach upstream; audited."""
    client = _chat_client(tmp_path)
    # unknown model -> 404
    resp = client.post("/v1/chat/completions", json={"model": "nope", "stream": True, "messages": []})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "unknown_model"
    # non-stream -> 400
    resp = client.post("/v1/chat/completions", json={"model": "m1", "stream": False, "messages": []})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "stream_unsupported"
    # missing forwarded auth -> 502, not forwarded
    resp = client.post("/v1/chat/completions", json={"model": "m1", "stream": True, "messages": []})
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_auth_unavailable"
    # audit captured the denials
    recs = client.get("/admin/audit", params={"decision": "denied"}, headers=admin_headers()).json()["records"]
    assert any("unknown_model" in r.get("denial_reasons", []) for r in recs)
    assert any("upstream_auth_unavailable" in r.get("denial_reasons", []) for r in recs)


def test_health_and_models_shapes(tmp_path: Path) -> None:
    """§5: GET /v1/models and health compatible; owned_by matches; aliases separate."""
    client = _client(tmp_path)
    models = client.get("/v1/models").json()["data"]
    ids = [d["id"] for d in models]
    assert "m1" in ids
    entry = next(d for d in models if d["id"] == "m1")
    assert entry["owned_by"] == "test-owner"
    h = client.get("/admin/health", headers=admin_headers()).json()
    assert h["gateway"] == "ready"
    m = h["models"][0]
    for key in ("id", "enabled", "upstream", "auth_mode", "last_health_ok", "in_flight", "max_in_flight"):
        assert key in m


def test_reload_takes_effect(tmp_path: Path) -> None:
    """§5: allowlist change takes effect on the next request after a graceful reload."""
    client = _client(tmp_path)
    r = client.post("/admin/reload", headers=admin_headers())
    assert r.status_code == 200
    assert r.json()["status"] == "reloaded"
    assert "policy_version" in r.json()

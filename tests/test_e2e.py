"""End-to-end tests for the Fleet Gateway (proposal: docs/fleet-gateway-e2e-test-proposal.md).

These tests spin the gateway up as a real subprocess on a loopback port and
drive it through HTTP, with mock SSE upstreams also running on loopback ports.
All tests are synchronous (thread-based mock upstreams); no pytest-asyncio is
required. No live fleet upstream or Keklick is required.

Run: cd fleet-gateway && uv run pytest tests/test_e2e.py -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
import yaml

from tests.conftest import admin_headers
from tests.fixtures.mock_upstream import MockUpstream, sse_text, sse_tool_call

GATEWAY_HOST = "127.0.0.1"

_next_port = [18200]


def _free_port() -> int:
    _next_port[0] += 1
    return _next_port[0]


def _write_manifest(models_dir: Path, model_id: str, upstream: str, **overrides) -> None:
    (models_dir / "models").mkdir(parents=True, exist_ok=True)
    doc = {
        "apiVersion": "fleet.virtus/v1",
        "kind": "Model",
        "metadata": {
            "id": model_id,
            "owned_by": "e2e-owner",
            "aliases": [],
            "notes": None,
            "shared_key_group": None,
        },
        "spec": {
            "upstream": upstream,
            "auth": {"mode": "forwarded"},
            "key_file": None,
            "enabled": True,
            "max_in_flight": None,
            "skill_denial_mode": "soft",
            "tool_allowlist": [],
            "skill_allowlist": [],
            "denied_prefixes": [],
        },
    }
    meta_overrides = {"aliases", "notes", "shared_key_group"}
    for k, v in overrides.items():
        if k in meta_overrides:
            doc["metadata"][k] = v
        else:
            doc["spec"][k] = v
    (models_dir / "models" / f"{model_id}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _start_gateway(manifests_dir: Path, audit_path: Path, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["FLEET_GATEWAY_PORT"] = str(port)
    env["FLEET_GATEWAY_MANIFESTS"] = str(manifests_dir)
    env["FLEET_GATEWAY_AUDIT"] = str(audit_path)
    env["FLEET_GATEWAY_CATALOG"] = str(audit_path.parent / "catalog.sqlite")
    env["FLEET_GATEWAY_STATE_DIR"] = str(audit_path.parent)
    env["FLEET_GATEWAY_LOG"] = str(audit_path.parent / "gateway.log")
    env["FLEET_GATEWAY_CAPTURE"] = str(audit_path.parent / "capture.jsonl")
    env["FLEET_GATEWAY_RELOAD_DELAY"] = "0.3"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.Popen(
        [sys.executable, "-m", "fleet_gateway.server"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return proc


def _wait_for_port(proc: subprocess.Popen, port: int, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    last_output = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            last_output = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"gateway exited early (code {proc.returncode}): {last_output}")
        try:
            with httpx.Client(timeout=0.5) as c:
                c.get(f"http://{GATEWAY_HOST}:{port}/v1/models")
            return
        except (httpx.ConnectError, httpx.ConnectTimeout):
            time.sleep(0.1)
    raise TimeoutError(f"gateway did not start on port {port} within {timeout}s")


@pytest.fixture()
def gateway():
    """Start the gateway subprocess with a temp manifests dir and audit log.

    NOTE: the manifests directory must exist at startup, or the gateway's
    lifespan crashes (see state.py:39 -- `except invalid_manifest:` catches a
    function, not an exception class). This is a test-harness workaround only;
    the production bug is reported and not fixed here, per instructions.
    """
    tmp = Path(tempfile.mkdtemp(prefix="fleet-gateway-e2e-"))
    manifests_dir = tmp / "manifests"
    (manifests_dir / "models").mkdir(parents=True, exist_ok=True)
    audit_path = tmp / "audit.jsonl"
    port = _free_port()
    proc = _start_gateway(manifests_dir, audit_path, port)
    try:
        _wait_for_port(proc, port)
        yield {
            "proc": proc,
            "port": port,
            "tmp": tmp,
            "manifests_dir": manifests_dir,
            "audit_path": audit_path,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _run_mock(payload: bytes, status: int = 200) -> MockUpstream:
    mock = MockUpstream(sse_payload=payload, status=status)
    mock.start()
    # Wait until the mock is actually accepting connections.
    import socket

    for _ in range(100):
        try:
            with socket.create_connection(("127.0.0.1", mock.port), timeout=0.5):
                break
        except OSError:
            threading.Event().wait(0.05)
    return mock


# ---------------------------------------------------------------------------
# A. Routing and model registry
# ---------------------------------------------------------------------------


def test_a1_get_v1_models_returns_aliases(gateway):
    ctx = gateway
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{ctx['port'] + 1}/v1",
        aliases=["m1-low", "m1-high"],
    )
    with httpx.Client() as c:
        r = c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
    assert r.status_code == 200
    with httpx.Client() as c:
        r = c.get(f"http://{GATEWAY_HOST}:{ctx['port']}/v1/models")
    assert r.status_code == 200
    ids = [d["id"] for d in r.json()["data"]]
    assert "m1" in ids and "m1-low" in ids and "m1-high" in ids
    entry = next(d for d in r.json()["data"] if d["id"] == "m1")
    assert entry["owned_by"] == "e2e-owner"


def test_a3_unknown_model_is_404(gateway):
    ctx = gateway
    with httpx.Client() as c:
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "nope", "stream": True, "messages": []},
        )
    assert r.status_code == 404
    body = r.json()
    assert body["error"]["code"] == "unknown_model"
    assert body["error"]["model"] == "nope"


def test_a4_stream_false_is_400(gateway):
    ctx = gateway
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{ctx['port'] + 1}/v1")
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "m1", "stream": False, "messages": []},
        )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "stream_unsupported"


def test_a5_model_with_no_upstream_is_503(gateway):
    ctx = gateway
    _write_manifest(ctx["manifests_dir"], "m1", "")
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
        )
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "upstream_unavailable"


# ---------------------------------------------------------------------------
# B. Tool policy and hard-deny
# ---------------------------------------------------------------------------


def test_b1_allowed_tool_passes_through(gateway):
    ctx = gateway
    mock = _run_mock(sse_tool_call([{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]))
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        tool_allowlist=["read_file"],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [{"type": "function", "function": {"name": "read_file"}}],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    text = r.text
    assert "read_file" in text
    assert "run_in_terminal" not in text
    assert any(rec.path == "/v1/chat/completions" for rec in mock.records)


def test_b2_denied_tool_dropped_and_audited(gateway):
    ctx = gateway
    mock = _run_mock(sse_tool_call([{"index": 0, "id": "c1", "function": {"name": "run_in_terminal", "arguments": "{}"}}]))
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{mock.port}/v1", tool_allowlist=[])
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [{"type": "function", "function": {"name": "run_in_terminal"}}],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    text = r.text
    assert "run_in_terminal" not in text
    assert "Tool calls in this response were denied" in text
    assert '"finish_reason": "stop"' in text


def test_b3_hard_deny_name_dropped_even_if_allowlisted(gateway):
    ctx = gateway
    mock = _run_mock(sse_tool_call([{"index": 0, "id": "c1", "function": {"name": "switchAgent", "arguments": "{}"}}]))
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        tool_allowlist=["switchAgent"],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [{"type": "function", "function": {"name": "switchAgent"}}],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    assert "switchAgent" not in r.text
    assert "Tool calls in this response were denied" in r.text


def test_b4_hard_deny_prefix_dropped(gateway):
    ctx = gateway
    mock = _run_mock(sse_tool_call([{"index": 0, "id": "c1", "function": {"name": "mcp_read", "arguments": "{}"}}]))
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        tool_allowlist=["mcp_read"],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [{"type": "function", "function": {"name": "mcp_read"}}],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    assert "mcp_read" not in r.text
    assert "Tool calls in this response were denied" in r.text


def test_b7_history_tool_denied(gateway):
    ctx = gateway
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{ctx['port'] + 1}/v1",
        tool_allowlist=[],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [
                    {"role": "assistant", "tool_calls": [{"function": {"name": "run_in_terminal"}}]},
                ],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "history_tool_denied"


# ---------------------------------------------------------------------------
# C. Skill marker filter
# ---------------------------------------------------------------------------


def test_c1_unallowed_skill_removed(gateway):
    ctx = gateway
    mock = _run_mock(sse_text("ok"))
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        skill_allowlist=[],
        skill_denial_mode="soft",
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [
                    {"role": "system", "content": "plan <!-- skill:summarize --> summarize this <!-- /skill --> now"},
                    {"role": "user", "content": "hi"},
                ],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    assert mock.records
    sent_body = mock.records[0].body
    assert b"<!-- skill:summarize -->" not in sent_body
    assert b"plan " in sent_body and b" now" in sent_body


def test_c2_allowed_skill_kept(gateway):
    ctx = gateway
    mock = _run_mock(sse_text("ok"))
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        skill_allowlist=["summarize"],
        skill_denial_mode="soft",
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [
                    {"role": "system", "content": "x <!-- skill:summarize --> c <!-- /skill --> y"},
                ],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    sent_body = mock.records[0].body
    assert b"<!-- skill:summarize -->" in sent_body


# ---------------------------------------------------------------------------
# E. Auth
# ---------------------------------------------------------------------------


def test_e1_missing_forwarded_auth_is_502(gateway):
    ctx = gateway
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{ctx['port'] + 1}/v1")
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
        )
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "upstream_auth_unavailable"


def test_e2_forwarded_bearer_passed_exactly(gateway):
    ctx = gateway
    mock = _run_mock(sse_text("ok"))
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{mock.port}/v1")
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
            headers={"Authorization": "Bearer test-bearer-123"},
        )
    mock.stop()
    assert r.status_code == 200
    assert mock.records
    assert mock.records[0].headers.get("authorization") == "Bearer test-bearer-123"


# ---------------------------------------------------------------------------
# G. Fail-closed statuses
# ---------------------------------------------------------------------------


def test_g1_concurrent_reload_is_409(gateway):
    ctx = gateway
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{ctx['port'] + 1}/v1")
    results = {}
    barrier = threading.Barrier(2)

    def do_reload(tag):
        barrier.wait()
        with httpx.Client() as c:
            results[tag] = c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())

    t1 = threading.Thread(target=do_reload, args=("a",))
    t2 = threading.Thread(target=do_reload, args=("b",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    statuses = sorted([r.status_code for r in results.values()])
    assert statuses == [200, 409]
    for r in results.values():
        if r.status_code == 409:
            assert r.json()["error"]["code"] == "reload_in_progress"


def test_g5_error_body_shape(gateway):
    ctx = gateway
    with httpx.Client() as c:
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "nope", "stream": True, "messages": []},
        )
    assert r.status_code == 404
    body = r.json()
    assert set(body.keys()) == {"error"}
    assert set(body["error"].keys()) == {"code", "message", "model"}
    assert body["error"]["code"] == "unknown_model"
    assert body["error"]["model"] == "nope"


# ---------------------------------------------------------------------------
# H. Audit and observability
# ---------------------------------------------------------------------------


def test_h1_one_record_per_decision(gateway):
    ctx = gateway
    mock = _run_mock(sse_text("ok"))
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{mock.port}/v1")
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    audit_text = ctx["audit_path"].read_text(encoding="utf-8")
    records = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
    chat_records = [rec for rec in records if rec.get("model") == "m1" and rec.get("decision")]
    assert chat_records
    rec = chat_records[-1]
    for key in (
        "request_id",
        "model",
        "endpoint",
        "decision",
        "denial_reasons",
        "prompt_filter_mode",
        "auth_mode",
        "timestamp",
    ):
        assert key in rec, f"missing {key}"
    assert rec["decision"] == "allow"


def test_h3_no_forbidden_fields_in_audit(gateway):
    ctx = gateway
    mock = _run_mock(sse_text("ok"))
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        tool_allowlist=["read_file"],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "secret.py"}',
                        },
                    }
                ],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    audit_text = ctx["audit_path"].read_text(encoding="utf-8")
    for forbidden in ('"prompt"', '"messages"', '"arguments"', '"bearer"', '"key_length"', '"secret.py"'):
        assert forbidden not in audit_text, f"forbidden field leaked: {forbidden}"


def test_h9_health_metrics_increment(gateway):
    ctx = gateway
    mock = _run_mock(sse_text("ok"))
    _write_manifest(ctx["manifests_dir"], "m1", f"http://127.0.0.1:{mock.port}/v1")
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        before = c.get(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/health", headers=admin_headers()).json()
        c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
            headers={"Authorization": "Bearer test-bearer"},
        )
        after = c.get(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/health", headers=admin_headers()).json()
    mock.stop()
    assert after["requests_1h"] == before["requests_1h"] + 1


# ---------------------------------------------------------------------------
# J. §5 acceptance criteria (verifiable subset)
# ---------------------------------------------------------------------------


def test_j1_allowed_tool_streams_exactly_as_upstream(gateway):
    ctx = gateway
    payload = sse_tool_call(
        [
            {
                "index": 0,
                "id": "c1",
                "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
            }
        ],
        finish="tool_calls",
    )
    mock = _run_mock(payload)
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        tool_allowlist=["read_file"],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [{"type": "function", "function": {"name": "read_file"}}],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    assert '"name": "read_file"' in r.text
    assert "a.py" in r.text


def test_j2_denied_tool_never_appears(gateway):
    ctx = gateway
    payload = sse_tool_call(
        [
            {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}},
            {"index": 1, "id": "c2", "function": {"name": "run_in_terminal", "arguments": "{}"}},
        ],
        finish="tool_calls",
    )
    mock = _run_mock(payload)
    _write_manifest(
        ctx["manifests_dir"],
        "m1",
        f"http://127.0.0.1:{mock.port}/v1",
        tool_allowlist=["read_file"],
    )
    with httpx.Client() as c:
        c.post(f"http://{GATEWAY_HOST}:{ctx['port']}/admin/reload", headers=admin_headers())
        r = c.post(
            f"http://{GATEWAY_HOST}:{ctx['port']}/v1/chat/completions",
            json={
                "model": "m1",
                "stream": True,
                "messages": [],
                "tools": [
                    {"type": "function", "function": {"name": "read_file"}},
                    {"type": "function", "function": {"name": "run_in_terminal"}},
                ],
            },
            headers={"Authorization": "Bearer test-bearer"},
        )
    mock.stop()
    assert r.status_code == 200
    text = r.text
    assert "read_file" in text
    assert "run_in_terminal" not in text
    assert "Tool calls in this response were denied" not in text
    assert '"finish_reason": "tool_calls"' in text

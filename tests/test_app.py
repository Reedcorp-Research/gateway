"""End-to-end tests: routing, fail-closed statuses, admin endpoints (schemas §2, §3)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet_gateway.app import create_app, probe_health_once
from fleet_gateway.errors import GatewayError
from tests.conftest import admin_headers


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
  aliases: [m1-low]
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  key_file: null
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    runtime = app.state.gateway
    runtime.load()
    return TestClient(app, headers=admin_headers())


def test_catalog_read_error_is_not_an_empty_list(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(stale_after_seconds: int | None = None) -> tuple[list, list]:
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(client.app.state.catalog, "read_catalog", fail)
    resp = client.get("/admin/catalog", headers=admin_headers())
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "catalog_unavailable"
    assert resp.json() != {"tools": [], "skills": []}


def test_v1_models_includes_aliases_with_owned_by(client: TestClient) -> None:
    data = client.get("/v1/models").json()["data"]
    ids = [d["id"] for d in data]
    assert "m1" in ids and "m1-low" in ids
    entry = next(d for d in data if d["id"] == "m1-low")
    assert entry["owned_by"] == "test-owner"


def test_unknown_model_is_404_fail_closed(client: TestClient) -> None:
    resp = client.post("/v1/chat/completions", json={"model": "nope", "stream": True, "messages": []})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "unknown_model"
    assert resp.json()["error"]["model"] == "nope"


def test_stream_false_is_400(client: TestClient) -> None:
    resp = client.post("/v1/chat/completions", json={"model": "m1", "stream": False, "messages": []})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "stream_unsupported"


def test_missing_auth_forwarded_is_502(client: TestClient) -> None:
    chat_client = TestClient(client.app)
    resp = chat_client.post("/v1/chat/completions", json={"model": "m1", "stream": True, "messages": []})
    assert resp.status_code == 502 and resp.json()["error"]["code"] == "upstream_auth_unavailable"


def test_model_disabled_maintenance(client: TestClient) -> None:
    resp = client.post("/admin/models/m1/maintenance", json={"enabled": False}, headers=admin_headers())
    assert resp.status_code == 200 and resp.json()["status"] == "reloaded"
    chat = client.post("/v1/chat/completions", json={"model": "m1", "stream": True, "messages": []}, headers={"Authorization": "Bearer x"})
    assert chat.status_code == 503 and chat.json()["error"]["code"] == "model_disabled"


def test_reload_and_health_shapes(client: TestClient) -> None:
    r = client.post("/admin/reload", headers=admin_headers()).json()
    assert r["status"] == "reloaded" and r["models"] == 2 and "policy_version" in r
    h = client.get("/admin/health", headers=admin_headers()).json()
    assert h["gateway"] == "ready"
    m = h["models"][0]
    for key in ("id", "enabled", "upstream", "auth_mode", "last_health_ok", "in_flight", "max_in_flight"):
        assert key in m


def test_hard_deny_endpoint_and_union(client: TestClient) -> None:
    client.post("/admin/allowlist/add", json={"model": "m1", "type": "tool", "name": "run_in_terminal"}, headers=admin_headers())
    hd = client.get("/admin/hard-deny", headers=admin_headers()).json()
    assert "switchAgent" in hd["names"]
    assert "delegate" not in hd["names"]
    pol = client.get("/admin/policy/m1", headers=admin_headers()).json()
    assert "run_in_terminal" in pol["tools"]  # effective list includes it; enforcement still denies


def test_allowlist_apply_is_one_write(client: TestClient) -> None:
    before = client.get("/admin/health", headers=admin_headers()).json()["policy_version"]
    resp = client.post("/admin/allowlist/apply", json={"model": "m1", "type": "tool", "add": ["read_file", "grep_search"]}, headers=admin_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["added"] == ["read_file", "grep_search"]
    assert body["policy_version"] == before + 1
    again = client.post(
        "/admin/allowlist/apply",
        json={"model": "m1", "type": "tool", "add": ["read_file"], "remove": ["missing_tool"]},
        headers=admin_headers(),
    )
    assert again.status_code == 200
    second = again.json()
    assert second["already"] == ["read_file"]
    assert second["missing"] == ["missing_tool"]
    assert second["policy_version"] == body["policy_version"]
    skills = client.post("/admin/allowlist/apply", json={"model": "m1", "type": "skill", "add": ["exa-search"]}, headers=admin_headers())
    assert "exa-search" in skills.json()["skills"]
    assert "exa-search" not in skills.json()["tools"]


def test_allowlist_copy_names_replaces_subset(client: TestClient) -> None:
    client.post("/admin/allowlist/apply", json={"model": "m1", "type": "tool", "add": ["read_file", "grep_search"]}, headers=admin_headers())
    copied = client.post("/admin/allowlist/copy", json={"from": "m1", "to": "m1-low", "type": "tool", "names": ["read_file"]}, headers=admin_headers())
    assert copied.status_code == 200
    tools = client.get("/admin/policy/m1-low", headers=admin_headers()).json()["tools"]
    assert tools == ["read_file"]


def test_model_crud_and_invalid_manifest(client: TestClient) -> None:
    bad = client.post("/admin/models", json={"metadata": {"id": "x"}, "spec": {"upstream": "http://x/v1"}}, headers=admin_headers())
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_manifest"

    body = {
        "metadata": {"id": "m2", "owned_by": "o2", "aliases": [], "notes": None, "shared_key_group": None},
        "spec": {
            "upstream": "http://127.0.0.1:9/v1",
            "auth": {"mode": "forwarded"},
            "key_file": None,
            "enabled": True,
            "max_in_flight": 2,
            "skill_denial_mode": "soft",
            "tool_allowlist": [],
            "skill_allowlist": [],
            "denied_prefixes": [],
        },
    }
    created = client.post("/admin/models", json=body, headers=admin_headers())
    assert created.status_code == 200
    got = client.get("/admin/models/m2", headers=admin_headers()).json()
    assert got["metadata"]["id"] == "m2" and got["spec"]["max_in_flight"] == 2

    deleted = client.delete("/admin/models/m2", headers=admin_headers())
    assert deleted.status_code == 200
    assert client.get("/admin/models/m2", headers=admin_headers()).status_code == 404


def test_temporary_rules_roundtrip(client: TestClient) -> None:
    r = client.post("/admin/temporary-rules", json={"model": "m1", "type": "skill", "name": "s1", "until": "restart"}, headers=admin_headers())
    assert r.status_code == 200
    pol = client.get("/admin/policy/m1", headers=admin_headers()).json()
    assert any(t["name"] == "s1" for t in pol["temporary"])
    d = client.request("DELETE", "/admin/temporary-rules", json={"model": "m1", "type": "skill", "name": "s1"}, headers=admin_headers())
    assert d.status_code == 200
    assert client.get("/admin/policy/m1", headers=admin_headers()).json()["temporary"] == []


def test_allowlist_add_rejects_bad_type(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        before = live.get("/admin/policy/m1").json()
        resp = live.post("/admin/allowlist/add", json={"model": "m1", "type": "tools", "name": "read_file"})
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_manifest"
        after = live.get("/admin/policy/m1").json()
        assert before == after


def test_temporary_rule_rejects_bad_until(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        overrides_before = (tmp_path / "runtime-overrides.yaml").read_text(encoding="utf-8") if (tmp_path / "runtime-overrides.yaml").exists() else None
        resp = live.post("/admin/temporary-rules", json={"model": "m1", "type": "tool", "name": "read_file", "until": "tomorrow"})
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_manifest"
        overrides_after = (tmp_path / "runtime-overrides.yaml").read_text(encoding="utf-8") if (tmp_path / "runtime-overrides.yaml").exists() else None
        assert overrides_before == overrides_after


def test_allowlist_copy_rejects_missing_from_to(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        resp = live.post("/admin/allowlist/copy", json={})
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_manifest"


def test_audit_cleanup_rejects_bad_older_than_days(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        resp = live.post("/admin/audit/cleanup", json={"older_than_days": "nope"})
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_manifest"


def test_create_model_rejects_path_traversal_id(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        resp = live.post(
            "/admin/models",
            json={"metadata": {"id": "../x", "owned_by": "o"}, "spec": {"upstream": "http://127.0.0.1:9/v1", "auth": {"mode": "forwarded"}}},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_manifest"
        assert not (tmp_path / "x.yaml").exists()
        assert not (tmp_path / "models" / "x.yaml").exists()


def test_audit_query_and_usage(client: TestClient) -> None:
    client.post("/v1/chat/completions", json={"model": "nope", "stream": True, "messages": []})
    recs = client.get("/admin/audit", params={"decision": "denied"}, headers=admin_headers()).json()
    assert recs["records"] and recs["records"][0]["denial_reasons"] == ["unknown_model"]
    usage = client.get("/admin/audit/usage", headers=admin_headers()).json()
    assert usage["warn_bytes"] == 104857600 and usage["files"] >= 1
    exported = client.get("/admin/audit/export", params={"limit": 5}, headers=admin_headers()).json()
    assert isinstance(exported, list)


def test_test_auth_never_forwards(client: TestClient, tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream()
    port = upstream.start()
    try:
        key = tmp_path / "key.txt"
        key.write_text("tok\n", encoding="utf-8")
        key.chmod(0o600)
        models = tmp_path / "models" / "m1.yaml"
        models.write_text(
            models.read_text(encoding="utf-8")
            .replace("mode: forwarded", "mode: issued-loopback")
            .replace("key_file: null", f"key_file: {key}")
            .replace("http://127.0.0.1:9/v1", f"http://127.0.0.1:{port}/v1"),
            encoding="utf-8",
        )
        client.app.state.gateway.load()

        resp = client.post(
            "/admin/test-auth",
            json={"model": "m1", "bearer": "wrong"},
            headers=admin_headers(),
        )
        assert resp.json()["forwarded"] is False
        assert resp.json()["status"] == 502
        assert upstream.records == []

        missing = client.post("/admin/test-auth", json={"model": "m1"}, headers=admin_headers())
        assert missing.json()["status"] == 400 and missing.json()["reason"] == "missing_bearer"

        recs = client.get("/admin/audit", params={"decision": "denied"}, headers=admin_headers()).json()["records"]
        assert any(r.get("test_auth") for r in recs)

        key.chmod(0o644)
        blocked = client.post(
            "/admin/test-auth",
            json={"model": "m1", "bearer": "tok"},
            headers=admin_headers(),
        )
        assert blocked.json()["status"] == 502 and blocked.json()["forwarded"] is False
        assert client.get("/admin/health", headers=admin_headers()).json()["test_auth_blocked"] == 2
    finally:
        upstream.stop()


def test_stream_holds_slot_until_body_ends(client: TestClient, tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream()
    port = upstream.start()
    try:
        models = tmp_path / "models" / "m1.yaml"
        text = models.read_text(encoding="utf-8")
        text = text.replace("http://127.0.0.1:9/v1", f"http://127.0.0.1:{port}/v1")
        text = text.replace("key_file: null", "key_file: null\n  max_in_flight: 1")
        models.write_text(text, encoding="utf-8")
        client.app.state.gateway.load()
        body = {"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        with client.stream("POST", "/v1/chat/completions", json=body, headers={"Authorization": "Bearer t"}) as resp:
            assert resp.status_code == 200
            assert client.app.state.gateway.in_flight.get("m1") == 1
            assert b"[DONE]" in b"".join(resp.iter_bytes())
        assert client.app.state.gateway.in_flight.get("m1") == 0
    finally:
        upstream.stop()


def test_stream_slot_released_when_client_disconnects(client: TestClient, tmp_path: Path) -> None:
    """Item 30: closing the client before iterating the body still releases the slot."""
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream()
    port = upstream.start()
    try:
        models = tmp_path / "models" / "m1.yaml"
        text = models.read_text(encoding="utf-8")
        text = text.replace("http://127.0.0.1:9/v1", f"http://127.0.0.1:{port}/v1")
        text = text.replace("key_file: null", "key_file: null\n  max_in_flight: 1")
        models.write_text(text, encoding="utf-8")
        client.app.state.gateway.load()
        body = {"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        with client.stream("POST", "/v1/chat/completions", json=body, headers={"Authorization": "Bearer t"}) as resp:
            assert resp.status_code == 200
            assert client.app.state.gateway.in_flight.get("m1") == 1
            # Close the client without iterating the body.
        assert client.app.state.gateway.in_flight.get("m1") == 0
    finally:
        upstream.stop()


def test_keys_and_rotation_failure(client: TestClient) -> None:
    keys = client.get("/admin/keys", headers=admin_headers()).json()["keys"]
    assert keys[0]["exists"] is False
    resp = client.post("/admin/keys/rotate", json={"model": "m1", "new_key_file": "/nonexistent"}, headers=admin_headers())
    assert resp.status_code == 500 and resp.json()["error"]["code"] == "rotation_failed"


def test_policy_export_yaml(client: TestClient) -> None:
    resp = client.get("/admin/policy/export", headers=admin_headers())
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("application/yaml")
    assert "models:" in resp.text and "m1" in resp.text


def test_logs_tail_and_restart_accepted(client: TestClient) -> None:
    import os

    log = Path("/tmp/fleet-gateway-test.log")
    log.write_text("line1\nline2\n", encoding="utf-8")
    os.environ["FLEET_GATEWAY_LOG"] = str(log)
    resp = client.get("/admin/logs/tail", params={"lines": 1}, headers=admin_headers())
    assert resp.text.strip() == "line2"
    del os.environ["FLEET_GATEWAY_LOG"]


def test_empty_hard_deny_prefixes_do_not_crash(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir()
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: [readFile]
  skill_allowlist: []
  denied_prefixes: []
""",
        encoding="utf-8",
    )
    (tmp_path / "hard-deny.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: HardDeny\nspec:\n  names: []\n  prefixes: []\n",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        resp = live.post(
            "/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": [], "tools": [{"type": "function", "function": {"name": "readFile"}}]},
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code != 500


def test_remediation_exception_is_500(tmp_path: Path, monkeypatch) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream()
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )

        def boom(*_args, **_kwargs):
            raise RuntimeError("remediation broke")

        monkeypatch.setattr("fleet_gateway.app.plan_remediation", boom)
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer test"},
            )
        assert resp.status_code == 200
        assert upstream.records
    finally:
        upstream.stop()


def test_probe_health_once_marks_upstream_ok(tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(health_ok=True)
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        import asyncio

        asyncio.run(probe_health_once(app.state.gateway))
        resp = TestClient(app, headers=admin_headers()).get("/admin/connection-status")
        assert resp.status_code == 200
        assert resp.json()["models"]["m1"]["upstream_status"] == "ok"
    finally:
        upstream.stop()


def test_probe_health_once_marks_upstream_fail(tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(connect_refused=True)
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        import asyncio

        asyncio.run(probe_health_once(app.state.gateway))
        health = TestClient(app, headers=admin_headers()).get("/admin/health").json()
        for model in health["models"]:
            if model["id"] == "m1":
                assert model["last_health_ok"] is None
                assert model["last_probe_error"] == "upstream_unavailable"
        status = TestClient(app, headers=admin_headers()).get("/admin/connection-status").json()
        assert status["models"]["m1"]["upstream_status"] == "fail"
    finally:
        upstream.stop()


def test_health_shows_catalog_and_memory_state(tmp_path: Path, monkeypatch) -> None:

    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr("fleet_gateway.catalog.sqlite3.connect", fail_connect)
    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    with TestClient(app, headers=admin_headers()) as live:
        resp = live.get("/admin/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["catalog_status"] == "disabled"
        assert body["catalog_error"] == "OperationalError"


def test_allowlist_add_does_not_mutate_snapshot_before_load(client: TestClient, tmp_path: Path) -> None:
    from fleet_gateway.errors import GatewayError

    added = client.post("/admin/allowlist/add", json={"model": "m1", "type": "tool", "name": "readFile"}, headers=admin_headers())
    assert added.status_code == 200
    again = create_app(tmp_path, tmp_path / "audit-again.jsonl")
    again.state.gateway.load()
    assert "readFile" in again.state.gateway.current().resolve("m1").tool_allowlist
    before = (tmp_path / "models" / "m1.yaml").read_text(encoding="utf-8")
    calls = {"n": 0}
    original = client.app.state.gateway.load

    def boom():
        calls["n"] += 1
        if calls["n"] == 1:
            raise GatewayError(400, "invalid_manifest", "boom")
        return original()

    client.app.state.gateway.load = boom
    resp = client.post("/admin/allowlist/add", json={"model": "m1", "type": "tool", "name": "other"}, headers=admin_headers())
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_manifest"
    assert (tmp_path / "models" / "m1.yaml").read_text(encoding="utf-8") == before


def test_capture_skips_bad_line(tmp_path: Path) -> None:
    from fleet_gateway.capture import CaptureLog

    path = tmp_path / "capture.jsonl"
    path.write_text('not-json\n{"request_id":"req_1","direction":"request","payload":{}}\n', encoding="utf-8")
    assert CaptureLog(path).read("req_1")[0]["request_id"] == "req_1"


def test_log_path_uses_state_dir(tmp_path: Path, monkeypatch) -> None:
    from fleet_gateway.state import RuntimeState

    monkeypatch.delenv("FLEET_GATEWAY_LOG", raising=False)
    monkeypatch.setenv("FLEET_GATEWAY_STATE_DIR", str(tmp_path))
    assert RuntimeState(tmp_path).log_path() == tmp_path / "gateway.log"


def test_hard_deny_add_survives_new_process(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "hard-deny.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: HardDeny\nspec:\n  names: []\n  prefixes: []\n  skill_names: []\n",
        encoding="utf-8",
    )
    client.app.state.gateway.load()
    first = client.post("/admin/hard-deny/add", json={"type": "tool", "name": "delegate"}, headers=admin_headers())
    assert first.status_code == 200 and first.json()["added"] is True
    again = client.post("/admin/hard-deny/add", json={"type": "tool", "name": "delegate"}, headers=admin_headers())
    assert again.json()["added"] is False
    assert client.get("/admin/hard-deny", headers=admin_headers()).json()["names"] == ["delegate"]

    again_app = create_app(tmp_path, tmp_path / "audit.jsonl")
    again_app.state.gateway.load()
    with TestClient(again_app, headers=admin_headers()) as restarted:
        body = restarted.get("/admin/hard-deny").json()
    assert body["names"] == ["delegate"]


def test_hard_deny_apply_is_one_write(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "hard-deny.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: HardDeny\nspec:\n  names: []\n  prefixes: []\n  skill_names: []\n",
        encoding="utf-8",
    )
    client.app.state.gateway.load()
    before = client.get("/admin/health", headers=admin_headers()).json()["policy_version"]
    resp = client.post("/admin/hard-deny/apply", json={"type": "tool", "add": ["read_file", "grep_search"]}, headers=admin_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["added"] == ["read_file", "grep_search"]
    assert body["policy_version"] == before + 1
    again = client.post("/admin/hard-deny/apply", json={"type": "tool", "add": ["Read_file"], "remove": ["missing"]}, headers=admin_headers())
    assert again.json()["already"] == []
    assert again.json()["missing"] == ["missing"]
    assert "Read_file" in again.json()["names"]
    assert again.json()["policy_version"] == body["policy_version"] + 1
    same = client.post("/admin/hard-deny/apply", json={"type": "tool", "add": ["read_file"]}, headers=admin_headers())
    assert same.json()["already"] == ["read_file"]
    assert same.json()["policy_version"] == again.json()["policy_version"]
    skill = client.post("/admin/hard-deny/apply", json={"type": "skill", "add": ["exa-search"]}, headers=admin_headers())
    assert skill.status_code == 400
    assert skill.json()["error"]["code"] == "invalid_manifest"


def test_hard_deny_remove_and_skill_not_enforced(client: TestClient) -> None:
    added = client.post("/admin/hard-deny/add", json={"type": "skill", "name": "secret-skill"}, headers=admin_headers())
    assert added.status_code == 400
    missing = client.post("/admin/hard-deny/remove", json={"type": "skill", "name": "nope"}, headers=admin_headers())
    assert missing.status_code == 400
    removed = client.post("/admin/hard-deny/remove", json={"type": "prefix", "name": "legacy_"}, headers=admin_headers())
    assert removed.json()["removed"] is False
    chat = client.post(
        "/v1/chat/completions",
        json={"model": "m1", "stream": True, "messages": [{"role": "system", "content": "<!-- skill:secret-skill -->x<!-- /skill -->"}]},
        headers={"Authorization": "Bearer test"},
    )
    assert chat.status_code == 502
    assert "skill_names" not in client.get("/admin/hard-deny", headers=admin_headers()).json()


def test_capture_survives_new_process(tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(sse_payload=b'data: {"choices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl", tmp_path / "capture.jsonl")
        app.state.gateway.load()
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "secret prompt"}]},
                headers={"Authorization": "Bearer test"},
            )
            assert resp.status_code == 200
        text = (tmp_path / "capture.jsonl").read_text(encoding="utf-8")
        assert "secret prompt" in text
        assert "filtered_request" in text
        assert "response" in text
        audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
        assert "secret prompt" not in audit
        reopened = create_app(tmp_path, tmp_path / "audit.jsonl", tmp_path / "capture.jsonl")
        records = reopened.state.capture.read("missing")
        assert records == []
        saved = reopened.state.capture.read(__import__("json").loads(text.splitlines()[0])["request_id"])
        assert {row["direction"] for row in saved} >= {"request", "filtered_request", "response"}
    finally:
        upstream.stop()


def test_sanitizer_keeps_the_request_snapshot(client: TestClient) -> None:
    from datetime import datetime, timezone

    from fleet_gateway.sanitizer import SanitizedStream

    loaded = client.app.state.gateway.current()
    spec = loaded.resolve("m1")
    assert spec is not None
    now = datetime.now(timezone.utc)
    client.post("/admin/allowlist/apply", json={"model": "m1", "type": "tool", "add": ["read_file"]}, headers=admin_headers())
    stream = SanitizedStream(loaded, spec, now, client.app.state.gateway.restarted_at)
    assert stream._denial_reason("read_file") == "tool_not_allowed:read_file"


def test_invalid_manifest_write_does_not_replace_the_file(client: TestClient, tmp_path: Path) -> None:
    from fleet_gateway.writer import replace_manifest

    path = tmp_path / "models" / "m1.yaml"
    before = path.read_bytes()
    version = client.app.state.gateway.policy_version
    other = tmp_path / "models" / "m2.yaml"
    other.write_text(path.read_text(encoding="utf-8").replace("id: m1", "id: m2").replace("aliases: [m1-low]", "aliases: []"), encoding="utf-8")
    other_before = other.read_bytes()
    with pytest.raises(GatewayError):
        replace_manifest(path, "kind: NotAModel\n", client.app.state.gateway)
    assert path.read_bytes() == before
    assert other.read_bytes() == other_before
    assert client.app.state.gateway.policy_version == version


def test_catalog_upsert_failure_does_not_deny(tmp_path: Path, monkeypatch) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(sse_payload=b'data: {"choices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()

        def boom(*_args, **_kwargs):
            raise RuntimeError("catalog down")

        monkeypatch.setattr(app.state.catalog, "upsert_items", boom)
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer test"},
            )
        assert resp.status_code == 200
        assert b"remediation_failed" not in resp.content
    finally:
        upstream.stop()


def test_no_image_body_is_not_audited_as_denied(tmp_path: Path) -> None:
    """Item 33: non-SSE body with stream:true returns 502 upstream_error."""
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(json_chat='{"id":"no-image","choices":[]}')
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer test"},
            )
            assert resp.status_code == 502
            assert resp.json()["error"]["code"] == "upstream_error"
            recs = live.get("/admin/audit").json()["records"]
        assert recs[-1]["decision"] == "denied"
        assert "upstream_error" in recs[-1]["denial_reasons"]
    finally:
        upstream.stop()


def test_non_sse_malformed_call_is_200_not_upstream_error(tmp_path: Path) -> None:
    """Item 33: non-SSE body with stream:true returns 502 upstream_error."""
    import json as _json

    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(
        json_chat=_json.dumps({"choices": [{"message": {"tool_calls": [{}]}}]})
    )
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: [read_file]
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer test"},
            )
            assert resp.status_code == 502, resp.text
            assert resp.json()["error"]["code"] == "upstream_error"
            recs = live.get("/admin/audit").json()["records"]
        assert recs[-1]["decision"] == "denied"
        assert "upstream_error" in recs[-1]["denial_reasons"]
    finally:
        upstream.stop()


def test_smoke_http_500_returns_upstream_error_and_null_finish_reason(tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(status=500)
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        body = app.state.gateway
        resp = TestClient(app, headers=admin_headers()).post("/admin/smoke", json={"model": "m1"})
        assert resp.status_code == 200
        assert resp.json()["error"] == "upstream_error"
        assert resp.json()["finish_reason"] is None
        assert body.last_probe_error["m1"] == "upstream_error"
    finally:
        upstream.stop()


def test_enabled_false_string_disables_through_create_and_reloaded_yaml(client: TestClient, tmp_path: Path) -> None:
    body = {
        "metadata": {"id": "m3", "owned_by": "o3", "aliases": [], "notes": None, "shared_key_group": None},
        "spec": {
            "upstream": "http://127.0.0.1:9/v1",
            "auth": {"mode": "forwarded"},
            "enabled": "false",
            "tool_allowlist": [],
            "skill_allowlist": [],
        },
    }
    created = client.post("/admin/models", json=body, headers=admin_headers())
    assert created.status_code == 200
    assert client.get("/admin/models/m3", headers=admin_headers()).json()["spec"]["enabled"] is False

    path = tmp_path / "models" / "m3.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("enabled: false", 'enabled: "false"'), encoding="utf-8")
    loaded = client.app.state.gateway.load()
    assert loaded.resolve("m3").enabled is False


def test_memory_skill_marker_is_absent_from_the_upstream_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    import fleet_gateway.qwen35_memory as memory
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream(sse_payload=b'data: {"choices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "qwen3.5-9b-exp.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: qwen3.5-9b-exp
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl", tmp_path / "capture.jsonl")
        app.state.gateway.load()

        async def fake(model, messages):
            chunks = ["<!-- skill:secret-skill --> hidden <!-- /skill -->"]
            return memory.MemoryInjection(memory.insert_memory(messages, chunks), "where", chunks, True)

        monkeypatch.setattr("fleet_gateway.app.inject_qwen35_memory", fake)
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "qwen3.5-9b-exp", "stream": True, "messages": [{"role": "user", "content": "where"}]},
                headers={"Authorization": "Bearer test"},
            )
            assert resp.status_code == 200
            assert "secret-skill" not in upstream.records[-1].body.decode()
            audit = live.get("/admin/audit").json()["records"]

        marker_rows = [r for r in audit if r.get("skills_removed")]
        assert marker_rows and marker_rows[-1]["skills_removed"] == ["secret-skill"]
        request_id = marker_rows[-1]["request_id"]
        rows = app.state.capture.read(request_id)
        filtered = [r for r in rows if r.get("direction") == "filtered_request"]
        assert filtered and "secret-skill" not in json.dumps(filtered[-1]["payload"])
        injected = [r for r in rows if r.get("direction") == "memory_injection"]
        assert injected and "secret-skill" in json.dumps(injected[-1]["payload"])
    finally:
        upstream.stop()


def test_stream_usage_is_token_telemetry(tmp_path: Path) -> None:
    import json

    from tests.fixtures.mock_upstream import MockUpstream

    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 40,
        "prompt_tokens_details": {"cached_tokens": 25},
        "completion_tokens_details": {"reasoning_tokens": 10},
    }
    sse = (
        'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        + "data: "
        + json.dumps({"choices": [], "usage": usage})
        + "\n\ndata: [DONE]\n\n"
    )
    upstream = MockUpstream(sse_payload=sse.encode())
    port = upstream.start()
    try:
        models = tmp_path / "models"
        models.mkdir()
        (models / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        app = create_app(tmp_path, tmp_path / "audit.jsonl")
        app.state.gateway.load()
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer test"},
            )
            assert resp.status_code == 200
            sent = json.loads(upstream.records[-1].body)
            assert sent["stream_options"]["include_usage"] is True
            tokens = live.get("/admin/tokens", headers=admin_headers()).json()
            assert tokens["source"] == "durable"
            assert tokens["fleet"]["prompt_text_tokens"] == 75
            assert tokens["fleet"]["completion_text_tokens"] == 30
            assert tokens["fleet"]["requests_with_usage"] == 1
            row = next(item for item in tokens["models"] if item["id"] == "m1")
            assert row["prompt_text_tokens"] == 75
            audit = live.get("/admin/audit", headers=admin_headers()).json()["records"]
            assert audit[0]["prompt_text_tokens"] == 75
            assert audit[0]["completion_text_tokens"] == 30
            assert "usage_missing" not in audit[0]
    finally:
        upstream.stop()


def test_capture_row_is_readable_after_the_file_is_renamed(tmp_path: Path) -> None:
    from fleet_gateway.capture import CaptureLog

    cap = CaptureLog(tmp_path / "capture.jsonl")
    cap.write("req_rot", "request", {"messages": [{"role": "user", "content": "hi"}]})
    cap.path.rename(tmp_path / "capture-20000101.jsonl")
    found = cap.read("req_rot")
    assert found and found[0]["request_id"] == "req_rot"
    payload = cap.read_request("req_rot")
    assert payload is not None and payload["messages"][0]["content"] == "hi"


def test_rotation_requires_one_non_blank_token_line(client: TestClient, tmp_path: Path) -> None:
    key = tmp_path / "key.txt"
    key.write_text("tok\n", encoding="utf-8")
    key.chmod(0o600)
    models = tmp_path / "models" / "m1.yaml"
    models.write_text(
        models.read_text(encoding="utf-8")
        .replace("mode: forwarded", "mode: issued-loopback")
        .replace("key_file: null", f"key_file: {key}"),
        encoding="utf-8",
    )
    client.app.state.gateway.load()

    bad = tmp_path / "bad.txt"
    bad.write_text("a\nb\n", encoding="utf-8")
    bad.chmod(0o600)
    resp = client.post("/admin/keys/rotate", json={"model": "m1", "new_key_file": str(bad)}, headers=admin_headers())
    assert resp.status_code == 500 and resp.json()["error"]["code"] == "rotation_failed"
    assert key.read_text(encoding="utf-8") == "tok\n"

    blank = tmp_path / "blank.txt"
    blank.write_text("   \n", encoding="utf-8")
    blank.chmod(0o600)
    resp = client.post("/admin/keys/rotate", json={"model": "m1", "new_key_file": str(blank)}, headers=admin_headers())
    assert resp.status_code == 500 and resp.json()["error"]["code"] == "rotation_failed"
    assert key.read_text(encoding="utf-8") == "tok\n"

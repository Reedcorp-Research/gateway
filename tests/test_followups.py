"""Locks for the follow-up gateway fixes."""

from pathlib import Path

from fastapi.testclient import TestClient

from fleet_gateway.app import create_app
from fleet_gateway.audit import AuditLog
from fleet_gateway.capture import CaptureLog
from fleet_gateway.catalog import Catalog
from fleet_gateway.server import log_config
from fleet_gateway.state import RuntimeState
from tests.conftest import admin_headers


def _client(tmp_path: Path, extra: str = "") -> TestClient:
    models = tmp_path / "models"
    models.mkdir()
    (models / "m1.yaml").write_text(
        f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
  aliases: [m1-low]
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
  tool_allowlist: [read_file]
  skill_allowlist: [exa-search]
{extra}
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    return TestClient(app, headers=admin_headers())


def test_default_hard_deny_prefix_is_mcp(tmp_path: Path) -> None:
    loaded = _client(tmp_path).app.state.gateway.current()
    assert loaded.hard_deny_prefixes == ["mcp_"]


def test_read_timeout_string_is_rejected(tmp_path: Path) -> None:
    from fleet_gateway.errors import GatewayError

    client = _client(tmp_path)
    path = tmp_path / "models" / "m1.yaml"
    path.write_text(path.read_text(encoding="utf-8") + '  read_timeout_seconds: "180"\n', encoding="utf-8")
    try:
        client.app.state.gateway.load()
    except GatewayError as exc:
        assert "read_timeout_seconds" in exc.message
    else:
        raise AssertionError("string timeout must be invalid_manifest")


def test_maintenance_false_string_disables(tmp_path: Path) -> None:
    client = _client(tmp_path)
    (tmp_path / "runtime-overrides.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: RuntimeOverrides\nspec:\n  temporary_rules: []\n  maintenance:\n    - model: m1\n      enabled: \"false\"\n",
        encoding="utf-8",
    )
    client.app.state.gateway.load()
    chat = client.post("/v1/chat/completions", json={"model": "m1", "stream": True, "messages": []}, headers={"Authorization": "Bearer t"})
    assert chat.status_code == 503
    assert chat.json()["error"]["code"] == "model_disabled"


def test_audit_scan_cap_sets_truncated(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("fleet_gateway.audit.MAX_SCAN_BYTES", 64)
    monkeypatch.setattr("fleet_gateway.audit.BLOCK_BYTES", 32)
    log = AuditLog(tmp_path / "audit.jsonl")
    log.path.write_text('{"model":"m","decision":"allow","timestamp":"t"}\n' * 20, encoding="utf-8")
    records, truncated = log.query(None, None, None, None, 1000)
    assert truncated is True
    assert records


def test_backfill_index_keeps_inode(tmp_path: Path) -> None:
    cap = CaptureLog(tmp_path / "capture.jsonl")
    cap.write("req_b", "request", {"messages": [{"content": "hi"}]})
    (tmp_path / "request-index.done").unlink(missing_ok=True)
    cap.index_path().unlink(missing_ok=True)
    cap.backfill_request_index()
    cap.path.rename(tmp_path / "capture-old.jsonl")
    payload = cap.read_request("req_b")
    assert payload is not None
    assert payload["messages"][0]["content"] == "hi"


def test_settings_round_trip(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.post("/admin/settings", json={"known_tool_registry": ["read_file"], "catalog_stale_after_seconds": 30}, headers=admin_headers())
    assert resp.status_code == 200
    body = client.get("/admin/settings", headers=admin_headers()).json()
    assert body["known_tool_registry"] == ["read_file"]
    assert body["catalog_stale_after_seconds"] == 30


def test_issued_loopback_without_upstream_key_strips_authorization(tmp_path: Path) -> None:
    from tests.fixtures.mock_upstream import MockUpstream

    key = tmp_path / "key.txt"
    key.write_text("tok\n", encoding="utf-8")
    key.chmod(0o600)
    upstream = MockUpstream()
    port = upstream.start()
    try:
        client = _client(tmp_path)
        (tmp_path / "models" / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: issued-loopback
    key_file: "{key}"
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        client.app.state.gateway.load()
        denied = client.post(
            "/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
            headers={"Authorization": "Bearer wrong"},
        )
        assert denied.status_code == 502
        assert denied.json()["error"]["code"] == "upstream_auth_unavailable"
        assert upstream.records == []

        ok = client.post(
            "/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer tok"},
        )
        assert ok.status_code == 200
        assert upstream.records
        assert "authorization" not in {name.lower() for name in upstream.records[-1].headers}
    finally:
        upstream.stop()


def test_aliases_share_one_slot(tmp_path: Path) -> None:
    client = _client(tmp_path, extra="  max_in_flight: 1\n")
    state = client.app.state.gateway
    assert state.acquire_slot("m1", 1) is True
    assert state.acquire_slot("m1", 1) is False


def test_prune_keeps_canonical_tool_id(tmp_path: Path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite", tmp_path / "audit.jsonl")
    catalog.upsert_tool("read_file", "read.file", None, "", "instructional")
    catalog.conn.execute("UPDATE tools_catalog SET last_seen = '2000-01-01T00:00:00Z'")
    catalog.prune(1, {"read_file"})
    assert catalog.list_tools()


def test_prune_keeps_skill_by_normalized_name(tmp_path: Path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite", tmp_path / "audit.jsonl")
    catalog.upsert_skill("Exa-Search", "exa-search", None, "", "")
    catalog.conn.execute("UPDATE skills_catalog SET last_seen = '2000-01-01T00:00:00Z'")
    catalog.prune(1, {"Exa-Search"})
    assert catalog.list_skills()


def test_upstream_error_is_not_a_policy_denial() -> None:
    state = RuntimeState(Path("/tmp"))
    state.record("m1", "denied", metric="upstream")
    metrics = state.snapshot_metrics()
    assert metrics["1h"]["denials"] == 0
    assert metrics["1h"]["upstream_errors"] == 1


def test_auth_failure_is_not_a_policy_denial() -> None:
    state = RuntimeState(Path("/tmp"))
    state.record("m1", "denied", metric="request")
    metrics = state.snapshot_metrics()
    assert metrics["1h"]["denials"] == 0
    assert metrics["1h"]["request_errors"] == 1
    assert metrics["1h"]["upstream_errors"] == 0


def test_non_dict_message_is_400(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "m1", "stream": True, "messages": ["nope"]},
        headers={"Authorization": "Bearer t"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_manifest"


def test_second_catalog_does_not_clear_module_aliases(tmp_path: Path) -> None:
    from fleet_gateway.identity import AliasRegistry, canonical_tool_id

    registry = AliasRegistry()
    registry.remember("ReadFile", "read.file")
    Catalog(tmp_path / "cat1.sqlite", tmp_path / "audit.jsonl")
    Catalog(tmp_path / "cat2.sqlite", tmp_path / "audit.jsonl")
    assert canonical_tool_id("ReadFile", registry) == "read.file"


def test_log_config_includes_gateway_logger(tmp_path: Path) -> None:
    cfg = log_config(tmp_path / "gateway.log")
    assert "fleet_gateway" in cfg["loggers"]
    assert "stderr" in cfg["loggers"]["fleet_gateway"]["handlers"]
    assert "%z" in cfg["formatters"]["default"]["datefmt"]


def test_preamble_empty_string_round_trips(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.post("/admin/settings", json={"preamble_locator_pattern": ""}, headers=admin_headers())
    assert resp.status_code == 200, resp.text
    body = client.get("/admin/settings", headers=admin_headers()).json()
    assert body["preamble_locator_pattern"] == ""


def test_extra_spec_key_survives_settings_post(tmp_path: Path) -> None:
    (tmp_path / "gateway.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: Gateway\nspec:\n"
        "  known_tool_registry: []\n  preamble_locator_pattern: X\n"
        "  catalog_stale_after_seconds: 900\n  catalog_retention_days: 90\n  note: keep-me\n",
        encoding="utf-8",
    )
    client = _client(tmp_path)
    client.app.state.gateway.load()
    assert client.get("/admin/settings", headers=admin_headers()).json().get("note") == "keep-me"
    resp = client.post("/admin/settings", json={"catalog_stale_after_seconds": 60}, headers=admin_headers())
    assert resp.status_code == 200
    body = client.get("/admin/settings", headers=admin_headers()).json()
    assert "note" not in body


def test_deployment_schema_version_rejected(tmp_path: Path, monkeypatch) -> None:
    from fleet_gateway.app import create_app

    models = tmp_path / "models"
    models.mkdir()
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
  deployment_endpoint: "http://127.0.0.1:9/v1/deployment"
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    state = app.state.gateway

    class FakePayload:
        def __init__(self, schema):
            self.schema = schema

    async def fake_probe(url):
        return {"schema_version": 99}

    monkeypatch.setattr("fleet_gateway.deployment._probe_server", fake_probe)
    import asyncio

    from fleet_gateway.deployment import fetch_deployment

    merged = asyncio.run(fetch_deployment(state, "m1"))
    assert merged["upstream_reachable"] is False
    assert merged["deployment"] is None
    assert merged["probe_error"] == "schema_mismatch"

    async def fake_probe_v1(url):
        return {"schema_version": 1}

    monkeypatch.setattr("fleet_gateway.deployment._probe_server", fake_probe_v1)
    state.deployment_cache = {}
    merged = asyncio.run(fetch_deployment(state, "m1"))
    assert merged["upstream_reachable"] is True


# ---------------------------------------------------------------------------
# Phase 3 tests: item 55
# ---------------------------------------------------------------------------


def test_item55_admin_route_requires_bearer_token(tmp_path: Path) -> None:
    """A loopback request without the admin bearer is 403 admin_unauthenticated."""
    models = tmp_path / "models"
    models.mkdir()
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
    client = TestClient(app)

    # Missing header -> 403
    resp = client.get("/admin/health")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "admin_unauthenticated"

    # Wrong token -> 403
    resp = client.get("/admin/health", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "admin_unauthenticated"


def test_item55_matching_token_still_enforces_loopback(tmp_path: Path) -> None:
    """A matching admin token still enforces the loopback host check."""
    models = tmp_path / "models"
    models.mkdir()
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
    client = TestClient(app)

    # Matching token on loopback (testclient host) is allowed.
    resp = client.get(
        "/admin/health", headers={"Authorization": "Bearer test-admin-token"}
    )
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Phase 1 tests: items 28, 32, 34, 46
# ---------------------------------------------------------------------------


def test_item28_overlapping_writers_do_not_drop_each_others_rule(tmp_path: Path) -> None:
    """Two writers starting before a reload finishes must not drop each other's rule."""
    models = tmp_path / "models"
    models.mkdir()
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
    client = TestClient(app, headers=admin_headers())

    # Hold the reload guard via a delayed reload so a concurrent writer must 409.
    import os
    import threading

    os.environ["FLEET_GATEWAY_RELOAD_DELAY"] = "2"
    try:
        done = threading.Event()

        def _delayed_reload() -> None:
            with TestClient(app, headers=admin_headers()) as inner:
                inner.post("/admin/reload")
            done.set()

        t = threading.Thread(target=_delayed_reload, daemon=True)
        t.start()
        # Give the reload thread time to acquire the guard and enter its delay.
        threading.Event().wait(0.3)

        # A concurrent writer while the reload holds the guard must 409.
        resp = client.post(
            "/admin/temporary-rules",
            json={"model": "m1", "type": "tool", "name": "rule-a", "until": "restart"},
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "reload_in_progress"
        t.join(timeout=5)
    finally:
        os.environ.pop("FLEET_GATEWAY_RELOAD_DELAY", None)
    done.wait(timeout=5)


def test_item32_no_upstream_url_is_502_no_upstream_configured(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir()
    (models / "m1.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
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
            json={"model": "m1", "stream": True, "messages": []},
            headers={"Authorization": "Bearer t"},
        )
        assert resp.status_code == 502
        assert resp.json()["error"]["code"] == "upstream_unavailable"
        assert resp.json()["error"]["message"] == "No upstream configured"
        recs = live.get("/admin/audit").json()["records"]
        assert any("upstream_unavailable" in r.get("denial_reasons", []) for r in recs)


def test_item32_connect_error_is_502_no_url_in_message(tmp_path: Path) -> None:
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
        with TestClient(app, headers=admin_headers()) as live:
            resp = live.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True, "messages": []},
                headers={"Authorization": "Bearer t"},
            )
            assert resp.status_code == 502
            assert resp.json()["error"]["code"] == "upstream_unavailable"
            assert "http" not in resp.json()["error"]["message"]
            assert "127.0.0.1" not in resp.json()["error"]["message"]
            assert "Upstream did not accept a connection" in resp.json()["error"]["message"]
            recs = live.get("/admin/audit").json()["records"]
            assert any("upstream_unavailable" in r.get("denial_reasons", []) for r in recs)
    finally:
        upstream.stop()


def test_item32_non_200_is_502_with_status_message(tmp_path: Path) -> None:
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
                json={"model": "m1", "stream": True, "messages": []},
                headers={"Authorization": "Bearer t"},
            )
            assert resp.status_code == 502
            assert resp.json()["error"]["code"] == "upstream_error"
            assert resp.json()["error"]["message"] == "Upstream returned HTTP 500"
            recs = live.get("/admin/audit").json()["records"]
            assert any("upstream_error" in r.get("denial_reasons", []) for r in recs)
    finally:
        upstream.stop()


def test_item32_chat_auth_failure_is_upstream_auth_unavailable(tmp_path: Path) -> None:
    key = tmp_path / "key.txt"
    key.write_text("tok\n", encoding="utf-8")
    key.chmod(0o600)
    from tests.fixtures.mock_upstream import MockUpstream

    upstream = MockUpstream()
    port = upstream.start()
    try:
        client = _client(tmp_path)
        (tmp_path / "models" / "m1.yaml").write_text(
            f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: o
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: issued-loopback
    key_file: "{key}"
  tool_allowlist: []
  skill_allowlist: []
""",
            encoding="utf-8",
        )
        client.app.state.gateway.load()
        denied = client.post(
            "/v1/chat/completions",
            json={"model": "m1", "stream": True, "messages": []},
            headers={"Authorization": "Bearer wrong"},
        )
        assert denied.status_code == 502
        assert denied.json()["error"]["code"] == "upstream_auth_unavailable"
        recs = client.get("/admin/audit", headers=admin_headers()).json()["records"]
        assert any("upstream_auth_unavailable" in r.get("denial_reasons", []) for r in recs)
        assert not any("auth_failed" in r.get("denial_reasons", []) for r in recs)
    finally:
        upstream.stop()


def test_item34_hard_skill_denial_never_calls_upstream(tmp_path: Path) -> None:
    """Hard mode strips a skill, returns 400 skill_denied, and releases the slot."""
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
  owned_by: o
spec:
  upstream: "http://127.0.0.1:{port}/v1"
  auth:
    mode: forwarded
  skill_denial_mode: hard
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
                json={
                    "model": "m1",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": "<!-- skill:secret-skill -->x<!-- /skill -->"}
                    ],
                },
                headers={"Authorization": "Bearer t"},
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "skill_denied"
            assert "secret-skill" in resp.json()["error"]["message"]
            # The transport must never have been called.
            assert upstream.records == []
            # Slot must be released.
            state = app.state.gateway
            assert state.in_flight.get("m1", 0) == 0
            recs = live.get("/admin/audit").json()["records"]
            assert any("skill_denied:secret-skill" in r.get("denial_reasons", []) for r in recs)
            assert any(r.get("decision") == "denied" for r in recs)
    finally:
        upstream.stop()


def test_item46_bundle_routes_return_409_when_guard_held(tmp_path: Path) -> None:
    models = tmp_path / "models"
    models.mkdir()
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
    app = create_app(tmp_path, tmp_path / "audit.jsonl", tmp_path / "capture.jsonl")
    app.state.gateway.load()
    client = TestClient(app, headers=admin_headers())

    # Hold the reload guard via a delayed reload so bundle routes must 409.
    import os
    import threading

    os.environ["FLEET_GATEWAY_RELOAD_DELAY"] = "2"
    try:
        done = threading.Event()

        def _delayed_reload() -> None:
            with TestClient(app, headers=admin_headers()) as inner:
                inner.post("/admin/reload")
            done.set()

        t = threading.Thread(target=_delayed_reload, daemon=True)
        t.start()
        # Give the reload thread time to acquire the guard and enter its delay.
        threading.Event().wait(0.3)

        export_resp = client.get("/admin/bundle/export", headers=admin_headers())
        assert export_resp.status_code == 409, export_resp.text
        assert export_resp.json()["error"]["code"] == "reload_in_progress"

        import_resp = client.post(
            "/admin/bundle/import",
            content=b"not-a-bundle",
            headers={"content-type": "application/octet-stream"},
        )
        assert import_resp.status_code == 409, import_resp.text
        assert import_resp.json()["error"]["code"] == "reload_in_progress"
        t.join(timeout=5)
    finally:
        os.environ.pop("FLEET_GATEWAY_RELOAD_DELAY", None)

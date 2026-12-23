"""Corrections for the gateway review: payload, auth, probes, writes, metrics."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from fleet_gateway.app import probe_url
from fleet_gateway.auth import normalize_bearer_line, read_bearer
from fleet_gateway.errors import GatewayError
from fleet_gateway.manifests import ManifestLoader
from fleet_gateway.state import RuntimeState
from tests.conftest import admin_headers


def _client(tmp_path: Path) -> TestClient:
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
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    from fleet_gateway.app import create_app

    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.gateway.load()
    return TestClient(app, headers=admin_headers())


def test_probe_url_strips_v1_for_health() -> None:
    assert probe_url("http://192.0.2.40:8081/v1", "health") == "http://192.0.2.40:8081/health"
    assert probe_url("http://192.0.2.40:8081/v1", "models") == "http://192.0.2.40:8081/v1/models"


def test_bearer_file_accepts_raw_token_and_legacy_prefix(tmp_path: Path) -> None:
    assert normalize_bearer_line("raw-token") == "Bearer raw-token"
    assert normalize_bearer_line("Bearer raw-token") == "Bearer raw-token"
    try:
        normalize_bearer_line("Bearer ")
    except GatewayError:
        pass
    else:
        raise AssertionError("empty token must be rejected")
    path = tmp_path / "key"
    path.write_text("raw-token\n", encoding="utf-8")
    path.chmod(0o600)
    assert read_bearer(str(path)) == "Bearer raw-token"
    path.write_text("Bearer raw-token\n", encoding="utf-8")
    path.chmod(0o600)
    assert read_bearer(str(path)) == "Bearer raw-token"


def test_issued_loopback_accepts_double_space_bearer(tmp_path: Path) -> None:
    from fleet_gateway.auth import check_issued_loopback

    key = tmp_path / "key"
    key.write_text("secret\n", encoding="utf-8")
    key.chmod(0o600)
    from fleet_gateway.manifests import ModelSpec

    spec = ModelSpec(id="m1", owned_by="o", key_file=str(key), auth_mode="issued-loopback")
    assert check_issued_loopback(spec, "Bearer  secret") is None


def test_duplicate_create_does_not_write(tmp_path: Path) -> None:
    client = _client(tmp_path)
    body = {
        "metadata": {"id": "m1", "owned_by": "o"},
        "spec": {"upstream": "http://127.0.0.1:9/v1", "auth": {"mode": "forwarded"}},
    }
    resp = client.post("/admin/models", json=body, headers=admin_headers())
    assert resp.status_code == 400
    assert "m1.yaml" in os.listdir(tmp_path / "models")
    assert len(list((tmp_path / "models").glob("*.yaml"))) == 1


def test_policy_export_is_a_mapping(tmp_path: Path) -> None:
    client = _client(tmp_path)
    doc = yaml.safe_load(client.get("/admin/policy/export", headers=admin_headers()).text)
    assert isinstance(doc["models"], list)
    assert doc["models"][0]["id"] == "m1"


def test_omitted_hard_deny_keeps_defaults(tmp_path: Path) -> None:
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "m.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
""",
        encoding="utf-8",
    )
    (tmp_path / "hard-deny.yaml").write_text(
        "apiVersion: fleet.virtus/v1\nkind: HardDeny\nspec:\n  names: []\n",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    assert loaded.hard_deny_names == []
    assert loaded.hard_deny_prefixes == []


def test_restart_rules_dropped_on_process_start(tmp_path: Path) -> None:
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "m.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m
  owned_by: o
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: forwarded
""",
        encoding="utf-8",
    )
    (tmp_path / "runtime-overrides.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: RuntimeOverrides
spec:
  temporary_rules:
    - {model: m, type: tool, name: readFile, until: restart}
""",
        encoding="utf-8",
    )
    state = RuntimeState(tmp_path)
    state.load()
    state.drop_restart_rules()
    assert state.current().temporary_rules == []


def test_metrics_windows_are_separate_counts(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client.post("/v1/chat/completions", json={"model": "nope", "stream": True, "messages": []})
    health = client.get("/admin/health", headers=admin_headers()).json()
    assert health["requests_1h"] == 1
    assert health["requests_24h"] == 1
    assert health["denials_1h"] == 0
    assert health["request_errors_1h"] == 1

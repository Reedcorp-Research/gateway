"""Tests for the gateway deployment-config API (Model Server Deployment Config API).

Covers the three admin endpoints, the merge with gateway policy, alias resolution,
the TTL cache, cache invalidation on reload, and fail-closed degradation when the
model server's /v1/deployment endpoint is unreachable.
"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet_gateway.app import create_app
from tests.conftest import admin_headers

MODEL_YAML = """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m1
  owned_by: test-owner
  aliases: [m1-low]
spec:
  upstream: "http://127.0.0.1:8097/v1"
  deployment_endpoint: "http://127.0.0.1:{port}/v1/deployment"
  auth:
    mode: issued-loopback
  key_file: /home/operator/.config/gateway/keys/model-a
  tool_allowlist: [read_file, run_in_terminal]
  skill_allowlist: [search]
  skill_denial_mode: soft
"""

SERVER_PAYLOAD = {
    "schema_version": 1,
    "model_id": "m1",
    "aliases": ["m1-low"],
    "upstream": "http://127.0.0.1:8097/v1",
    "listen": "127.0.0.1:8097",
    "deployment_endpoint": "http://127.0.0.1:8097/v1/deployment",
    "model_path": "/models/Q4.gguf",
    "quantization": "Q4_K_M",
    "n_ctx": 160000,
    "n_gpu_layers": 99,
    "device": "CUDA1",
    "flash_attn": True,
    "draft_model": "/models/mtp.gguf",
    "spec_type": "draft-mtp",
    "thinking": {"reasoning_format": "deepseek"},
    "flags": {"mtp": True, "thinking": True, "vision": False, "tool_calling": True, "streaming": True},
}


class MockServer(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        body = json.dumps(SERVER_PAYLOAD).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Deployment-Schema", "1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def client(tmp_path: Path):
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()

    models = tmp_path / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(MODEL_YAML.format(port=port), encoding="utf-8")

    server = ThreadingHTTPServer(("127.0.0.1", port), MockServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)

    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    runtime = app.state.gateway
    runtime.load()
    client = TestClient(app, headers=admin_headers())
    try:
        yield client
    finally:
        server.shutdown()


def test_per_model_deployment_merge(client: TestClient):
    resp = client.get("/admin/models/m1/deployment", headers=admin_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["upstream_reachable"] is True
    assert body["deployment"]["quantization"] == "Q4_K_M"
    assert body["deployment"]["flags"]["thinking"] is True
    assert body["deployment"]["flags"]["vision"] is False
    # gateway policy subset merged in
    assert body["gateway"]["auth_mode"] == "issued-loopback"
    assert body["gateway"]["tool_allowlist"] == ["read_file", "run_in_terminal"]
    assert body["gateway"]["skill_allowlist"] == ["search"]
    assert body["gateway"]["key_file"] == "/home/operator/.config/gateway/keys/model-a"
    assert body["gateway"]["skill_denial_mode"] == "soft"
    assert body["policy_version"] == client.app.state.gateway.policy_version
    assert body["schema_version"] == 1


def test_alias_resolves_to_primary(client: TestClient):
    resp = client.get("/admin/models/m1-low/deployment", headers=admin_headers())
    assert resp.status_code == 200
    assert resp.json()["deployment"]["model_id"] == "m1"


def test_flags_endpoint(client: TestClient):
    resp = client.get("/admin/models/m1/deployment/flags", headers=admin_headers())
    assert resp.status_code == 200
    flags = resp.json()["flags"]
    assert flags["mtp"] is True
    assert flags["thinking"] is True
    assert flags["vision"] is False
    assert resp.json()["model_id"] == "m1"


def test_cache_prevents_second_probe(client: TestClient):
    client.get("/admin/models/m1/deployment", headers=admin_headers())
    first = MockServer.hits
    client.get("/admin/models/m1/deployment", headers=admin_headers())
    assert MockServer.hits == first, "cache should prevent repeat probe within TTL"


def test_reload_invalidates_cache(client: TestClient):
    client.get("/admin/models/m1/deployment", headers=admin_headers())
    first = MockServer.hits
    client.post("/admin/reload", headers=admin_headers())
    client.get("/admin/models/m1/deployment", headers=admin_headers())
    assert MockServer.hits > first, "reload must invalidate the cache"


def test_aggregate_endpoint_lists_primaries(client: TestClient):
    resp = client.get("/admin/deployments", headers=admin_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["policy_version"] == client.app.state.gateway.policy_version
    ids = [d["model_id"] for d in body["deployments"]]
    assert ids == ["m1"]  # aliases are not listed separately
    assert body["deployments"][0]["deployment"]["quantization"] == "Q4_K_M"


def test_unknown_model_is_404_fail_closed(client: TestClient):
    resp = client.get("/admin/models/nope/deployment", headers=admin_headers())
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "unknown_model"


def test_upstream_model_id_mismatch_is_surfaced(client: TestClient, monkeypatch):
    """A sidecar answering for another model must not be trusted silently.

    Observed live 2026-12-22: compute-4 :8193 returned a Nemotron descriptor
    while the manifest asked for qwen4-35b-compute-4.
    """
    monkeypatch.setitem(SERVER_PAYLOAD, "model_id", "nemotron-3.5-lightning-30b-a3b")
    body = client.get("/admin/models/m1/deployment", headers=admin_headers()).json()
    assert body["upstream_reachable"] is True
    assert body["upstream_model_mismatch"] == "nemotron-3.5-lightning-30b-a3b"
    # the payload is still returned, but the caller can see it is foreign
    assert body["deployment"]["model_id"] == "nemotron-3.5-lightning-30b-a3b"


def test_upstream_model_id_match_reports_no_mismatch(client: TestClient):
    body = client.get("/admin/models/m1/deployment", headers=admin_headers()).json()
    assert body["upstream_model_mismatch"] is None


def test_upstream_model_id_alias_reports_no_mismatch(client: TestClient, monkeypatch):
    monkeypatch.setitem(SERVER_PAYLOAD, "model_id", "m1-low")
    body = client.get("/admin/models/m1/deployment", headers=admin_headers()).json()
    assert body["upstream_model_mismatch"] is None


def test_unreachable_server_degrades(client: TestClient, tmp_path: Path):
    # Point a second model at a dead port: deployment null, policy still present.
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    dead = free.getsockname()[1]
    free.close()
    models = tmp_path / "models"
    (models / "m2.yaml").write_text(
        f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: m2
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:{dead}/v1"
  deployment_endpoint: "http://127.0.0.1:{dead}/v1/deployment"
  auth:
    mode: forwarded
""",
        encoding="utf-8",
    )
    client.app.state.gateway.load()
    resp = client.get("/admin/models/m2/deployment", headers=admin_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["upstream_reachable"] is False
    assert body["deployment"] is None
    assert body["upstream_model_mismatch"] is None
    # policy subset still present (fail-closed: gateway remains the policy source)
    assert body["gateway"]["auth_mode"] == "forwarded"
    assert body["gateway"]["enabled"] is True

"""Checks for the combined gateway plan."""

from pathlib import Path

from fastapi.testclient import TestClient

from fleet_gateway.app import create_app
from fleet_gateway.audit import AuditLog
from fleet_gateway.capture import CaptureLog
from tests.conftest import admin_headers


def test_connection_status_null_before_probe(tmp_path: Path) -> None:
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
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    with TestClient(app, headers=admin_headers()) as client:
        body = client.get("/admin/connection-status", headers=admin_headers()).json()
        assert body["models"]["m1"]["upstream_status"] is None
        failed = client.post("/admin/smoke", json={"model": "m1"}, headers=admin_headers()).json()
        assert failed["status"] == "fail"
        again = client.get("/admin/connection-status", headers=admin_headers()).json()
        assert again["models"]["m1"]["upstream_status"] == "fail"


def test_audit_query_newest_first(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    old = tmp_path / "audit-20000101.jsonl"
    old.write_text('{"timestamp":"2000-01-01T00:00:00Z","model":"old"}\n', encoding="utf-8")
    import os
    import time

    time.sleep(0.01)
    log.write({"timestamp": "2026-01-01T00:00:00Z", "model": "new"})
    os.utime(old, (1, 1))
    records, _truncated = log.query(None, None, None, None, 1)
    assert records[0]["model"] == "new"


def test_capture_reads_rotated_file(tmp_path: Path) -> None:
    cap = CaptureLog(tmp_path / "capture.jsonl")
    rotated = tmp_path / "capture-20000101.jsonl"
    rotated.write_text('{"request_id":"req_old","direction":"request","payload":{}}\n', encoding="utf-8")
    import os

    os.utime(rotated, (1, 1))
    found = cap.read("req_old")
    assert found and found[0]["request_id"] == "req_old"


def test_read_request_uses_index_offset(tmp_path: Path) -> None:
    cap = CaptureLog(tmp_path / "capture.jsonl")
    cap.write("req_new", "request", {"messages": [{"role": "user", "content": "hi"}]})
    cap.write("req_new", "response", {"line": "data: no"})
    payload = cap.read_request("req_new")
    assert payload is not None
    assert payload["messages"][0]["content"] == "hi"


def test_restart_still_accepted(tmp_path: Path) -> None:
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
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, tmp_path / "audit.jsonl")
    app.state.server = type("S", (), {"should_exit": False})()
    with TestClient(app, headers=admin_headers()) as client:
        resp = client.post("/admin/restart", headers=admin_headers())
        assert resp.status_code == 202

"""Bundle export, preview, and import."""

import io
import json
import os
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet_gateway.app import create_app
from fleet_gateway.bundle import policy_export_text
from fleet_gateway.errors import GatewayError
from tests.conftest import admin_headers


def _model(model_id: str, key_file: str, tools: list[str]) -> str:
    tool_text = ", ".join(tools)
    return f"""apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: {model_id}
  owned_by: test-owner
spec:
  upstream: "http://127.0.0.1:9/v1"
  auth:
    mode: issued-loopback
    key_file: "{key_file}"
  enabled: true
  tool_allowlist: [{tool_text}]
  skill_allowlist: []
"""


def _write_key(path: Path, token: str = "secret-token") -> None:
    path.write_text(token + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def _app(tmp_path: Path, key: Path) -> TestClient:
    models = tmp_path / "manifests" / "models"
    models.mkdir(parents=True)
    (models / "m1.yaml").write_text(_model("m1", str(key), ["read_file"]), encoding="utf-8")
    (tmp_path / "audit.jsonl").write_text('{"event":"audit"}\n', encoding="utf-8")
    (tmp_path / "capture.jsonl").write_text('{"event":"capture"}\n', encoding="utf-8")
    app = create_app(tmp_path / "manifests", tmp_path / "audit.jsonl", tmp_path / "capture.jsonl")
    app.state.gateway.load()
    return TestClient(app, headers=admin_headers())


def _members(raw: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for member in tar.getmembers():
            extracted = tar.extractfile(member)
            out[member.name] = extracted.read() if extracted is not None else b""
    return out


def test_export_includes_policy_and_omits_logs(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    resp = client.get("/admin/bundle/export", headers=admin_headers())
    assert resp.status_code == 200
    members = _members(resp.content)
    assert "audit.jsonl" not in members
    assert "capture.jsonl" not in members
    assert "catalog.sqlite-wal" not in members
    meta = json.loads(members["bundle.json"])
    loaded = client.app.state.gateway.current()
    expected = policy_export_text(
        loaded,
        __import__("datetime").datetime.fromisoformat(meta["now"].replace("Z", "+00:00")),
        client.app.state.gateway.restarted_at,
    )
    assert members["policy-export.yaml"].decode() == expected
    assert b"read_file" in members["policy-export.yaml"]


def test_bad_key_mode_refuses_export(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    os.chmod(key, 0o644)
    before = key.read_bytes()
    client = _app(tmp_path, key)
    resp = client.get("/admin/bundle/export", headers=admin_headers())
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bundle_rejected"
    assert key.read_bytes() == before


def test_preview_does_not_write(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    exported = client.get("/admin/bundle/export", headers=admin_headers()).content
    manifest = tmp_path / "manifests" / "models" / "m1.yaml"
    before = manifest.read_text(encoding="utf-8")
    resp = client.post(
        "/admin/bundle/preview",
        content=exported,
        headers={"content-type": "application/octet-stream", **admin_headers()},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "m1" in body["policy_models"]
    assert body["models_added"] == []
    assert manifest.read_text(encoding="utf-8") == before


def test_edited_policy_is_rejected(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    members = _members(client.get("/admin/bundle/export", headers=admin_headers()).content)
    members["policy-export.yaml"] = members["policy-export.yaml"].replace(b"read_file", b"other_tool")
    raw = _repack(members)
    before = (tmp_path / "manifests" / "models" / "m1.yaml").read_text(encoding="utf-8")
    resp = client.post(
        "/admin/bundle/import",
        content=raw,
        headers={"content-type": "application/octet-stream", **admin_headers()},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bundle_rejected"
    assert (tmp_path / "manifests" / "models" / "m1.yaml").read_text(encoding="utf-8") == before
    assert key.read_text(encoding="utf-8").strip() == "secret-token"


def test_import_replaces_model_and_key(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    other = tmp_path / "other-key"
    _write_key(other, "other-token")
    manifests = tmp_path / "incoming"
    (manifests / "models").mkdir(parents=True)
    (manifests / "models" / "m2.yaml").write_text(_model("m2", str(other), ["grep_search"]), encoding="utf-8")
    from fleet_gateway.manifests import ManifestLoader
    from fleet_gateway.state import utcnow

    loaded = ManifestLoader(manifests).load()
    now = utcnow()
    # Build a bundle from the live exporter by swapping the manifest dir is heavier.
    # Import the live export, then a second app exports the incoming tree.
    incoming_app = create_app(manifests, tmp_path / "in" / "audit.jsonl")
    incoming_app.state.gateway.load()
    incoming_app.state.catalog.upsert_skill("code-review", "code-review", None, None, "sample")
    exported = TestClient(incoming_app, headers=admin_headers()).get("/admin/bundle/export").content
    resp = client.post(
        "/admin/bundle/import",
        content=exported,
        headers={"content-type": "application/octet-stream", **admin_headers()},
    )
    assert resp.status_code == 200
    assert "m2" in client.app.state.gateway.current().models
    assert "m1" not in client.app.state.gateway.current().models
    assert other.read_text(encoding="utf-8").strip() == "other-token"
    assert oct(os.stat(other).st_mode & 0o777) == "0o600"
    import sqlite3

    catalog_path = client.app.state.catalog.path
    assert catalog_path is not None
    with sqlite3.connect(catalog_path) as con:
        names = [row[0] for row in con.execute("SELECT name FROM skills_catalog")]
    assert "code-review" in names
    meta = json.loads(_members(exported)["bundle.json"])
    from datetime import datetime

    frozen_now = datetime.fromisoformat(meta["now"].replace("Z", "+00:00"))
    frozen_restart = datetime.fromisoformat(meta["restarted_at"].replace("Z", "+00:00"))
    rendered = policy_export_text(client.app.state.gateway.current(), frozen_now, frozen_restart)
    assert rendered == _members(exported)["policy-export.yaml"].decode()
    assert loaded.resolve("m2") is not None
    assert now <= utcnow()


def test_failed_load_restores_manifests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    other = tmp_path / "other-key"
    _write_key(other, "other-token")
    manifests = tmp_path / "incoming"
    (manifests / "models").mkdir(parents=True)
    (manifests / "models" / "m2.yaml").write_text(_model("m2", str(other), ["grep_search"]), encoding="utf-8")
    incoming = create_app(manifests, tmp_path / "in" / "audit.jsonl")
    incoming.state.gateway.load()
    exported = TestClient(incoming).get("/admin/bundle/export").content
    runtime = client.app.state.gateway
    real = runtime.load
    calls = {"n": 0}

    def fail_once():
        calls["n"] += 1
        if calls["n"] == 1:
            raise GatewayError(400, "invalid_manifest", "boom")
        return real()

    monkeypatch.setattr(runtime, "load", fail_once)
    before = (tmp_path / "manifests" / "models" / "m1.yaml").read_text(encoding="utf-8")
    resp = client.post(
        "/admin/bundle/import",
        content=exported,
        headers={"content-type": "application/octet-stream", **admin_headers()},
    )
    assert resp.status_code == 400
    assert (tmp_path / "manifests" / "models" / "m1.yaml").read_text(encoding="utf-8") == before
    assert not (tmp_path / "manifests" / "models" / "m2.yaml").exists()


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tar:
        payload = b"nope"
        info = tarfile.TarInfo("../evil")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    resp = client.post(
        "/admin/bundle/preview",
        content=buf.getvalue(),
        headers={"content-type": "application/octet-stream"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bundle_rejected"
    assert not (tmp_path / "evil").exists()


def _repack(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_member_bytes_not_matching_sha256_is_bundle_rejected(tmp_path: Path) -> None:
    key = tmp_path / "virtus-key"
    _write_key(key)
    client = _app(tmp_path, key)
    members = _members(client.get("/admin/bundle/export", headers=admin_headers()).content)
    # bundle.json still records the original hash; the member bytes change.
    members["manifests/models/m1.yaml"] = members["manifests/models/m1.yaml"].replace(b"read_file", b"grep_search")
    resp = client.post(
        "/admin/bundle/import",
        content=_repack(members),
        headers={"content-type": "application/octet-stream"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bundle_rejected"
    assert "hash" in resp.json()["error"]["message"]
    assert (tmp_path / "manifests" / "models" / "m1.yaml").read_text(encoding="utf-8").count("read_file") == 1

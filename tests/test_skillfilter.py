"""Skill marker filter tests per functional specification §3.3 and schemas §1.4."""

from datetime import datetime, timezone
from pathlib import Path

from fleet_gateway.manifests import ManifestLoader
from fleet_gateway.skillfilter import filter_skills


def test_removes_unallowed_skill_from_system_message(tmp_path: Path) -> None:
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
  key_file: null
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    messages = [{"role": "system", "content": "before <!-- skill:summarize --> block <!-- /skill --> after"}]
    out, removed, mode = filter_skills(loaded, spec, messages, now, now)
    assert out[0]["content"] == "before  after"
    assert removed == ["summarize"]
    assert mode == "marker"


def test_keeps_allowed_skill_marker(tmp_path: Path) -> None:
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
  key_file: null
  tool_allowlist: []
  skill_allowlist: [summarize]
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    messages = [{"role": "system", "content": "x <!-- skill:summarize --> c <!-- /skill --> y"}]
    out, removed, mode = filter_skills(loaded, spec, messages, now, now)
    assert out[0]["content"] == "x <!-- skill:summarize --> c <!-- /skill --> y"
    assert removed == []
    assert mode == "marker"


def test_marker_outside_system_is_untouched(tmp_path: Path) -> None:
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
  key_file: null
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    messages = [{"role": "user", "content": "run <!-- skill:summarize --> c <!-- /skill --> now"}]
    out, removed, mode = filter_skills(loaded, spec, messages, now, now)
    assert out[0]["content"] == "run <!-- skill:summarize --> c <!-- /skill --> now"
    assert removed == []


def test_unclosed_marker_passthrough(tmp_path: Path) -> None:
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
  key_file: null
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    messages = [{"role": "system", "content": "a <!-- skill:summarize --> b (no close)"}]
    out, removed, mode = filter_skills(loaded, spec, messages, now, now)
    assert out[0]["content"] == "a <!-- skill:summarize --> b (no close)"
    assert removed == []
    assert mode == "passthrough"


def test_malformed_marker_passthrough(tmp_path: Path) -> None:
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
  key_file: null
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    messages = [{"role": "system", "content": "a <!-- skill:summarize! --> b"}]
    out, removed, mode = filter_skills(loaded, spec, messages, now, now)
    assert out[0]["content"] == "a <!-- skill:summarize! --> b"
    assert removed == []
    assert mode == "passthrough"


def test_list_system_content_removes_unlisted_skill(tmp_path: Path) -> None:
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
  key_file: null
  tool_allowlist: []
  skill_allowlist: []
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("m1")
    now = datetime.now(timezone.utc)
    messages = [{"role": "system", "content": [{"type": "text", "text": "<!-- skill:secret -->x<!-- /skill -->"}]}]
    out, removed, mode = filter_skills(loaded, spec, messages, now, now)
    assert "secret" not in str(out[0]["content"])
    assert removed == ["secret"]

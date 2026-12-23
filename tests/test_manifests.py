"""Tests for manifest loading (schemas §1.1–§1.5)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from fleet_gateway.errors import GatewayError
from fleet_gateway.manifests import ManifestLoader, audit_warn_bytes

MODEL_YAML = """apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: qwen3.5-9b-exp
  owned_by: virtus-qwen35
  aliases:
    - qwen3.5-9b-exp-low
  notes: bounded one-file coder
  shared_key_group: null
spec:
  upstream: "http://127.0.0.1:8097/v1"
  auth:
    mode: issued-loopback
    key_file: "/tmp/test-key"
  enabled: true
  max_in_flight: null
  skill_denial_mode: soft
  tool_allowlist: [read_file, grep_search]
  skill_allowlist: [code-review]
  denied_prefixes: [experimental_]
"""


def write_model(dir_: Path, text: str) -> Path:
    (dir_ / "models").mkdir(parents=True, exist_ok=True)
    path = dir_ / "models" / "qwen3.5-9b-exp.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_resolve_accepts_keklick_runtime_id(tmp_path: Path) -> None:
    write_model(tmp_path, MODEL_YAML)
    loaded = ManifestLoader(tmp_path).load()
    bare = loaded.resolve("qwen3.5-9b-exp")
    prefixed = loaded.resolve("virtus-qwen35:0:qwen3.5-9b-exp::thinking")
    assert prefixed is bare
    assert loaded.resolve("virtus-qwen35:0:missing") is None
    assert loaded.resolve("not:a:prefixed-id") is None


def test_loads_model_and_aliases(tmp_path: Path) -> None:
    write_model(tmp_path, MODEL_YAML)
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("qwen3.5-9b-exp")
    assert spec is not None and spec.owned_by == "virtus-qwen35"
    alias = loaded.resolve("qwen3.5-9b-exp-low")
    assert alias is spec
    assert loaded.primary_of["qwen3.5-9b-exp-low"] == "qwen3.5-9b-exp"


def test_missing_owned_by_is_invalid_manifest(tmp_path: Path) -> None:
    write_model(tmp_path, MODEL_YAML.replace("  owned_by: virtus-qwen35\n", ""))
    with pytest.raises(GatewayError) as exc:
        ManifestLoader(tmp_path).load()
    assert exc.value.code == "invalid_manifest" and exc.value.status == 400


def test_forwarded_mode_rejects_key_file(tmp_path: Path) -> None:
    yaml_text = MODEL_YAML.replace("mode: issued-loopback", "mode: forwarded").replace('key_file: "/tmp/test-key"', 'key_file: "/tmp/x"')
    write_model(tmp_path, yaml_text)
    with pytest.raises(GatewayError) as exc:
        ManifestLoader(tmp_path).load()
    assert exc.value.code == "invalid_manifest"


def test_duplicate_alias_refuses_to_start(tmp_path: Path) -> None:
    write_model(tmp_path, MODEL_YAML)
    (tmp_path / "models" / "dupe.yaml").write_text(MODEL_YAML.replace("id: qwen3.5-9b-exp", "id: qwen3.5-9b-exp-low"), encoding="utf-8")
    with pytest.raises(GatewayError) as exc:
        ManifestLoader(tmp_path).load()
    assert "duplicate" in exc.value.message


def test_runtime_overrides_are_additive_and_expire(tmp_path: Path) -> None:
    write_model(tmp_path, MODEL_YAML)
    (tmp_path / "runtime-overrides.yaml").write_text(
        """apiVersion: fleet.virtus/v1
kind: RuntimeOverrides
metadata:
  updated_at: "2026-11-21T07:00:00Z"
spec:
  temporary_rules:
    - model: qwen3.5-9b-exp
      type: tool
      name: run_in_terminal
      until: "restart"
    - model: qwen3.5-9b-exp
      type: skill
      name: debug-assistant
      until: "2026-11-21T12:00:00Z"
  maintenance:
    - model: qwen3.5-9b-exp
      enabled: false
""",
        encoding="utf-8",
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("qwen3.5-9b-exp")
    now = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
    restarted = datetime(2026, 11, 21, 7, 0, tzinfo=UTC)
    eff = loaded.effective(spec, now, restarted)
    assert "run_in_terminal" in eff.tools and "debug-assistant" in eff.skills
    # maintenance flag overrides spec.enabled
    assert loaded.is_enabled(spec) is False

    later = datetime(2026, 11, 21, 13, 0, tzinfo=UTC)
    eff2 = loaded.effective(spec, later, restarted)
    assert "debug-assistant" not in eff2.skills


def test_deployment_endpoint_round_trips(tmp_path: Path) -> None:
    from fleet_gateway import writer

    text = MODEL_YAML.replace(
        '  skill_allowlist: [code-review]\n',
        '  skill_allowlist: [code-review]\n  deployment_endpoint: "http://127.0.0.1:8197/v1/deployment"\n',
    )
    write_model(tmp_path, text)
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("qwen3.5-9b-exp")
    assert spec.deployment_endpoint == "http://127.0.0.1:8197/v1/deployment"
    # as_object surfaces it and the writer round-trips it back.
    assert spec.as_object()["spec"]["deployment_endpoint"] == "http://127.0.0.1:8197/v1/deployment"
    reparsed = writer.spec_from_body(yaml.safe_load(writer.model_to_yaml(spec)))
    assert reparsed.deployment_endpoint == "http://127.0.0.1:8197/v1/deployment"


def test_deployment_endpoint_defaults_to_none(tmp_path: Path) -> None:
    write_model(tmp_path, MODEL_YAML)
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("qwen3.5-9b-exp")
    assert spec.deployment_endpoint is None


def test_hard_deny_applies_after_allowlist_union(tmp_path: Path) -> None:
    write_model(
        tmp_path,
        MODEL_YAML.replace("tool_allowlist: [read_file, grep_search]", "tool_allowlist: [run_in_terminal]"),
    )
    loaded = ManifestLoader(tmp_path).load()
    spec = loaded.resolve("qwen3.5-9b-exp")
    assert loaded.tool_is_denied(spec, "run_in_terminal") is True
    assert loaded.tool_is_denied(spec, "read_file") is False
    assert loaded.tool_is_denied(spec, "experimental_thing") is True
    # skills are not subject to hard-deny
    assert loaded.tool_is_denied(spec, "switchAgent") is True
    assert loaded.tool_is_denied(spec, "delegate") is False


def test_audit_warn_bytes_default() -> None:
    assert audit_warn_bytes() == 104857600

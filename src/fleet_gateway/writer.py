"""Manifest writing for the admin endpoints (schemas §2.20–§2.27, §1.2)."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .errors import invalid_manifest
from .manifests import AUTH_MODES, SKILL_DENIAL_MODES, ManifestLoader, ModelSpec, TemporaryRule

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ALLOWLIST_TYPES = {"tool", "skill"}


def require_model_id(model_id: str) -> str:
    """Validate a model id before it is written to a manifest file name."""
    if not MODEL_ID_RE.fullmatch(model_id or ""):
        raise invalid_manifest("metadata.id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", model_id)
    return model_id


def require_allowlist_type(kind: str) -> str:
    """Validate the allow-list kind used by the admin endpoints."""
    if kind not in ALLOWLIST_TYPES:
        raise invalid_manifest("type must be tool or skill")
    return kind


def validate_temporary_rule(body: dict, primary: str) -> TemporaryRule:
    """Validate and build a temporary rule from an admin body.

    ``type`` is ``tool`` or ``skill``. ``name`` is a non-empty string without
    whitespace. ``until`` is ``restart`` or an ISO-8601 timestamp strictly in
    the future.
    """
    from datetime import UTC, datetime

    kind = body.get("type")
    if kind not in ALLOWLIST_TYPES:
        raise invalid_manifest("temporary rule type must be tool or skill")
    name = body.get("name") or ""
    if not name or any(ch.isspace() for ch in name):
        raise invalid_manifest("temporary rule name must be a non-empty string without whitespace")
    until = str(body.get("until", "restart"))
    if until != "restart":
        try:
            ts = datetime.fromisoformat(until)
        except ValueError as exc:
            raise invalid_manifest("temporary rule until must be restart or an ISO-8601 timestamp") from exc
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if ts <= datetime.now(UTC):
            raise invalid_manifest("temporary rule until must be in the future")
    return TemporaryRule(primary, kind, name, until)


def replace_manifest(path: Path, new_text: str, state) -> None:
    """Validate the new text against a copy of the manifest dir, then replace the live file."""
    from .errors import GatewayError

    backup = path.read_text(encoding="utf-8") if path.exists() else None
    root = Path(state.dir)
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        rel = Path(path.name)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "manifests"
        shutil.copytree(root, copy)
        dest = copy / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(new_text, encoding="utf-8")
        ManifestLoader(copy).load()
    atomic_write(path, new_text)
    try:
        state.load()
    except GatewayError:
        if backup is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write(path, backup)
        state.load()
        raise


def remove_manifest(state, path: Path) -> None:
    """Validate the tree without the manifest, then delete the live file."""
    from .errors import GatewayError

    backup = path.read_text(encoding="utf-8")
    root = Path(state.dir)
    rel = path.resolve().relative_to(root.resolve())
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "manifests"
        shutil.copytree(root, copy)
        (copy / rel).unlink()
        ManifestLoader(copy).load()
    path.unlink()
    try:
        state.load()
    except GatewayError:
        atomic_write(path, backup)
        state.load()
        raise


def parse_bool(value, field: str, model: str | None) -> bool:
    """A boolean, or the YAML strings "true"/"false". Anything else is invalid_manifest."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise invalid_manifest(f"{field} must be a boolean", model)


def parse_timeout(value, field: str, model: str | None) -> float | None:
    """A positive number of seconds, or absent. A string is invalid_manifest."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise invalid_manifest(f"{field} must be a positive number", model)
    return float(value)


def parse_limit(value, field: str, model: str | None) -> int | None:
    """A positive integer or absent. A string like "3" is invalid_manifest."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise invalid_manifest(f"{field} must be a positive integer", model)
    return value


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def model_to_yaml(spec: ModelSpec) -> str:
    doc = {
        "apiVersion": "fleet.virtus/v1",
        "kind": "Model",
        "metadata": {
            "id": spec.id,
            "owned_by": spec.owned_by,
            "aliases": spec.aliases,
            "notes": spec.notes,
            "shared_key_group": spec.shared_key_group,
        },
        "spec": {
            "upstream": spec.upstream,
            "auth": {
                "mode": spec.auth_mode,
                "key_file": spec.key_file,
                "upstream_key_file": spec.upstream_key_file,
            },
            "key_file": spec.key_file,
            "enabled": spec.enabled,
            "max_in_flight": spec.max_in_flight,
            "skill_denial_mode": spec.skill_denial_mode,
            "tool_allowlist": spec.tool_allowlist,
            "skill_allowlist": spec.skill_allowlist,
            "denied_prefixes": spec.denied_prefixes,
            "read_timeout_seconds": spec.read_timeout_seconds,
            "thinking": spec.thinking,
            "catalog_collector": spec.catalog_collector,
            "deployment_endpoint": spec.deployment_endpoint,
            "memory": spec.memory,
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def gateway_to_yaml(known_tool_registry: list[str], preamble: str, stale_after: int | None, retention_days: int | None, extra: dict | None = None) -> str:
    known_keys = {
        "known_tool_registry",
        "preamble_locator_pattern",
        "catalog_stale_after_seconds",
        "catalog_retention_days",
    }
    spec: dict[str, Any] = {
        "known_tool_registry": list(known_tool_registry),
        "preamble_locator_pattern": preamble,
        "catalog_stale_after_seconds": stale_after,
        "catalog_retention_days": retention_days,
    }
    if extra:
        for key, value in extra.items():
            if key in known_keys:
                continue
            spec[key] = value
    doc = {
        "apiVersion": "fleet.virtus/v1",
        "kind": "Gateway",
        "spec": spec,
    }
    return yaml.safe_dump(doc, sort_keys=False)


def hard_deny_to_yaml(names: list[str], prefixes: list[str]) -> str:
    doc = {
        "apiVersion": "fleet.virtus/v1",
        "kind": "HardDeny",
        "spec": {
            "names": list(names),
            "prefixes": list(prefixes),
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def overrides_to_yaml(loaded, updated_at: datetime) -> str:
    doc = {
        "apiVersion": "fleet.virtus/v1",
        "kind": "RuntimeOverrides",
        "metadata": {"updated_at": updated_at.strftime("%Y-%m-%dT%H:%M:%SZ")},
        "spec": {
            "temporary_rules": [{"model": r.model, "type": r.type, "name": r.name, "until": r.until} for r in loaded.temporary_rules],
            "maintenance": [{"model": m, "enabled": e} for m, e in sorted(loaded.maintenance.items())],
            "ignored_denials": loaded.ignored_denials,
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def model_path(dir_: Path, model_id: str) -> Path:
    path = dir_ / "models" / f"{model_id}.yaml"
    if not path.exists():
        raise invalid_manifest(f"no manifest file for '{model_id}'", model_id)
    return path


def spec_from_body(body: dict) -> ModelSpec:
    meta = body.get("metadata") or {}
    spec = body.get("spec") or {}
    model_id = require_model_id(meta.get("id") or "")
    if not model_id or not meta.get("owned_by"):
        raise invalid_manifest("metadata.id and metadata.owned_by are required", meta.get("id"))
    auth = spec.get("auth") or {}
    mode = auth.get("mode", "forwarded")
    sdm = spec.get("skill_denial_mode", "soft")
    if mode not in AUTH_MODES:
        raise invalid_manifest("auth.mode must be forwarded or issued-loopback", meta.get("id"))
    if sdm not in SKILL_DENIAL_MODES:
        raise invalid_manifest("skill_denial_mode must be soft or hard", meta.get("id"))
    key_file = auth.get("key_file", spec.get("key_file"))
    if mode == "forwarded" and key_file is not None:
        raise invalid_manifest("key_file must be null when mode is forwarded", meta.get("id"))
    prefixes = list(spec.get("denied_prefixes") or [])
    if any(prefix == "" for prefix in prefixes):
        raise invalid_manifest("denied_prefixes must not contain an empty string", meta.get("id"))
    return ModelSpec(
        id=model_id,
        owned_by=meta["owned_by"],
        aliases=list(meta.get("aliases") or []),
        notes=meta.get("notes"),
        shared_key_group=meta.get("shared_key_group"),
        upstream=spec.get("upstream"),
        auth_mode=mode,
        key_file=key_file,
        upstream_key_file=auth.get("upstream_key_file", spec.get("upstream_key_file")),
        enabled=parse_bool(spec.get("enabled", True), "enabled", meta.get("id")),
        max_in_flight=parse_limit(spec.get("max_in_flight"), "max_in_flight", meta.get("id")),
        skill_denial_mode=sdm,
        tool_allowlist=list(spec.get("tool_allowlist") or []),
        skill_allowlist=list(spec.get("skill_allowlist") or []),
        denied_prefixes=prefixes,
        read_timeout_seconds=parse_timeout(spec.get("read_timeout_seconds"), "read_timeout_seconds", meta.get("id")),
        thinking=spec.get("thinking"),
        catalog_collector=parse_bool(spec.get("catalog_collector", True), "catalog_collector", meta.get("id")),
        deployment_endpoint=(spec.get("deployment_endpoint") or None),
    )

"""Manifest loading per docs/fleet-gateway-schemas.md §1.1, §1.2, §1.3."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .errors import GatewayError, invalid_manifest

API_VERSION = "fleet.virtus/v1"
AUTH_MODES = {"forwarded", "issued-loopback"}
SKILL_DENIAL_MODES = {"soft", "hard"}
MARKER_NAME_RE = re.compile(r"[a-zA-Z0-9_-]+")
_VENDOR_INDEX = re.compile(r"^[a-z0-9_-]+:\d+:")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def keklick_base_id(model_id: str) -> str:
    """Map providerKey:idx:baseId[::configId] to baseId. Bare ids are unchanged."""
    head, _sep, _config = (model_id or "").partition("::")
    match = _VENDOR_INDEX.match(head)
    if match:
        head = head[match.end() :]
    return head


@dataclass
class ModelSpec:
    id: str
    owned_by: str
    aliases: list[str] = field(default_factory=list)
    notes: str | None = None
    shared_key_group: str | None = None
    upstream: str | None = None
    auth_mode: str = "forwarded"
    key_file: str | None = None
    upstream_key_file: str | None = None
    enabled: bool = True
    max_in_flight: int | None = None
    skill_denial_mode: str = "soft"
    tool_allowlist: list[str] = field(default_factory=list)
    skill_allowlist: list[str] = field(default_factory=list)
    denied_prefixes: list[str] = field(default_factory=list)
    read_timeout_seconds: float | None = None
    thinking: str | None = None
    catalog_collector: bool = True
    memory: str | None = None
    # Optional explicit URL for the model server's GET /v1/deployment endpoint.
    # When absent the deployment card reports not configured; the gateway never
    # synthesizes a URL from the listen port. Forwarders and the SSH tunnel always
    # supply this explicitly.
    deployment_endpoint: str | None = None

    def as_object(self) -> dict[str, Any]:
        return {
            "metadata": {
                "id": self.id,
                "owned_by": self.owned_by,
                "aliases": list(self.aliases),
                "notes": self.notes,
                "shared_key_group": self.shared_key_group,
            },
            "spec": {
                "upstream": self.upstream,
                "auth": {
                    "mode": self.auth_mode,
                    "key_file": self.key_file,
                    "upstream_key_file": self.upstream_key_file,
                },
                "key_file": self.key_file,
                "enabled": self.enabled,
                "max_in_flight": self.max_in_flight,
                "skill_denial_mode": self.skill_denial_mode,
                "tool_allowlist": list(self.tool_allowlist),
                "skill_allowlist": list(self.skill_allowlist),
                "denied_prefixes": list(self.denied_prefixes),
                "read_timeout_seconds": self.read_timeout_seconds,
                "thinking": self.thinking,
                "catalog_collector": self.catalog_collector,
                "deployment_endpoint": self.deployment_endpoint,
                "memory": self.memory,
            },
        }


@dataclass
class TemporaryRule:
    model: str
    type: str  # tool | skill
    name: str
    until: str  # "restart" | ISO-8601 timestamp

    def is_active(self, now: datetime, restarted_at: datetime) -> bool:
        if self.until == "restart":
            return True
        try:
            ts = datetime.fromisoformat(self.until)
        except ValueError:
            return False
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        # §1.2: a timestamp in the past is ignored (rule is not active).
        return ts > restarted_at and ts > now

    def as_object(self) -> dict[str, Any]:
        return {"type": self.type, "name": self.name, "until": self.until}


@dataclass
class EffectivePolicy:
    tools: list[str]
    skills: list[str]
    temporary: list[dict[str, Any]]

    def as_object(self) -> dict[str, Any]:
        return {"tools": sorted(self.tools), "skills": sorted(self.skills), "temporary": self.temporary}


@dataclass
class LoadedManifests:
    models: dict[str, ModelSpec]  # keyed by every registered id (primary + aliases)
    primary_of: dict[str, str]  # id -> primary model file id
    temporary_rules: list[TemporaryRule]
    maintenance: dict[str, bool]
    hard_deny_names: list[str]
    hard_deny_prefixes: list[str]
    known_tool_registry: list[str] = field(default_factory=list)
    preamble_locator_pattern: str = "BLOCKING REQUIREMENT:.*?(?=<skills>)"
    catalog_stale_after_seconds: int = 900
    catalog_retention_days: int = 90
    gateway_extra: dict = field(default_factory=dict)
    ignored_denials: list[dict] = field(default_factory=list)

    def resolve(self, model_id: str) -> ModelSpec | None:
        spec = self.models.get(model_id)
        if spec is not None:
            return spec
        bare = keklick_base_id(model_id)
        if bare != model_id:
            return self.models.get(bare)
        return None

    def is_enabled(self, spec: ModelSpec) -> bool:
        primary = self.primary_of[spec.id]
        flag = self.maintenance.get(primary)
        if flag is not None:
            return flag
        return spec.enabled

    def effective(self, spec: ModelSpec, now: datetime, restarted_at: datetime) -> EffectivePolicy:
        primary = self.primary_of[spec.id]
        active = [r for r in self.temporary_rules if r.model == primary and r.is_active(now, restarted_at)]
        tools = list(spec.tool_allowlist)
        skills = list(spec.skill_allowlist)
        for r in active:
            if r.type == "tool" and r.name not in tools:
                tools.append(r.name)
            elif r.type == "skill" and r.name not in skills:
                skills.append(r.name)
        return EffectivePolicy(tools, skills, [r.as_object() for r in active])

    def tool_is_denied(self, spec: ModelSpec, name: str, registry=None) -> bool:
        """Hard-deny applies to the raw name and its canonical id (§1.3).

        ``registry`` is the catalog alias table when the chat path has one. Matching
        then uses the same id as the allow-list check.
        """
        from .identity import canonical_tool_id

        cid = canonical_tool_id(name, registry)
        denied_ids = {canonical_tool_id(n, registry) for n in self.hard_deny_names}
        if cid in denied_ids or name in self.hard_deny_names:
            return True
        if _starts_with_any(name, spec.denied_prefixes) or _starts_with_any(name, self.hard_deny_prefixes):
            return True
        return _starts_with_any(cid, spec.denied_prefixes) or _starts_with_any(cid, self.hard_deny_prefixes)


def _starts_with_any(name: str, prefixes: list[str]) -> bool:
    return any(name.startswith(prefix) for prefix in prefixes if prefix)


def _optional_url(value: Any) -> str | None:
    """A deployment endpoint is an http(s) URL or absent. Blank is treated as absent."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text


DEFAULT_HARD_DENY_NAMES = [
    "executionSubagent",
    "exploreSubagent",
    "searchSubagent",
    "switchAgent",
    "runInTerminal",
    "run_in_terminal",
    "runNotebookCell",
]
DEFAULT_PREAMBLE = "BLOCKING REQUIREMENT:.*?(?=<skills>)"


class ManifestLoader:
    def __init__(self, manifests_dir: Path, state=None) -> None:
        self.dir = Path(manifests_dir)
        self.models_dir = self.dir / "models"
        self.state = state

    def load(self) -> LoadedManifests:
        models: dict[str, ModelSpec] = {}
        primary_of: dict[str, str] = {}

        if not self.models_dir.is_dir():
            raise invalid_manifest("models directory is missing")

        for path in sorted(self.models_dir.glob("*.yaml")):
            spec = self._read_model(path)
            for mid in [spec.id, *spec.aliases]:
                # §1.1: two files claiming the same id or alias refuse to start.
                if mid in models:
                    raise invalid_manifest(f"duplicate model id or alias: {mid}")
                models[mid] = spec
                primary_of[mid] = spec.id

        self._check_shared_key_groups(models)
        overrides = self._read_overrides()
        try:
            hard = self._read_hard_deny()
        except GatewayError as exc:
            self._count_load_failure(self.dir / "hard-deny.yaml", exc)
            raise
        try:
            settings = self._read_gateway_settings()
        except GatewayError as exc:
            self._count_load_failure(self.dir / "gateway.yaml", exc)
            raise

        return LoadedManifests(
            models=models,
            primary_of=primary_of,
            temporary_rules=overrides["temporary_rules"],
            maintenance=overrides["maintenance"],
            hard_deny_names=hard["names"],
            hard_deny_prefixes=hard["prefixes"],
            known_tool_registry=settings["known_tool_registry"],
            preamble_locator_pattern=settings["preamble_locator_pattern"],
            catalog_stale_after_seconds=settings["catalog_stale_after_seconds"],
            catalog_retention_days=settings["catalog_retention_days"],
            gateway_extra=settings["extra"],
            ignored_denials=overrides.get("ignored_denials", []),
        )

    def _count_load_failure(self, path: Path, exc: GatewayError) -> None:
        """Count only a parse failure on an existing hard-deny.yaml or gateway.yaml."""
        state = self.state
        if state is None or not path.exists():
            return
        state.remediation["gateway_allowlist_load_failed_total"] += 1

    def _check_shared_key_groups(self, models: dict[str, ModelSpec]) -> None:
        seen: dict[str, str | None] = {}
        for spec in models.values():
            group = spec.shared_key_group
            if not group:
                continue
            if group in seen and seen[group] != spec.key_file:
                raise invalid_manifest(f"shared_key_group {group} has more than one key_file")
            seen[group] = spec.key_file

    def _read_model(self, path: Path) -> ModelSpec:
        from .writer import parse_bool, parse_limit, parse_timeout

        doc = self._yaml(path)
        if doc.get("apiVersion") != API_VERSION or doc.get("kind") != "Model":
            raise invalid_manifest(f"{path.name}: apiVersion/kind must be {API_VERSION}/Model")
        meta = doc.get("metadata") or {}
        spec = doc.get("spec") or {}
        model_id = meta.get("id")
        owned_by = meta.get("owned_by")
        if not model_id or not owned_by:
            raise invalid_manifest(f"{path.name}: metadata.id and metadata.owned_by are required", model_id)
        if not MODEL_ID_RE.fullmatch(model_id or ""):
            raise invalid_manifest(f"{path.name}: metadata.id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", model_id)

        auth = spec.get("auth") or {}
        mode = auth.get("mode", "forwarded")
        if mode not in AUTH_MODES:
            raise invalid_manifest(f"{path.name}: auth.mode must be forwarded or issued-loopback", model_id)
        # Manifests written by the UI put key_file under auth; older writer put it on spec.
        key_file = auth.get("key_file", spec.get("key_file"))
        upstream_key_file = auth.get("upstream_key_file", spec.get("upstream_key_file"))
        if mode == "forwarded" and key_file is not None:
            raise invalid_manifest(f"{path.name}: key_file must be null when mode is forwarded", model_id)
        prefixes = list(spec.get("denied_prefixes") or [])
        if any(prefix == "" for prefix in prefixes):
            raise invalid_manifest(f"{path.name}: denied_prefixes must not contain an empty string", model_id)

        sdm = spec.get("skill_denial_mode", "soft")
        if sdm not in SKILL_DENIAL_MODES:
            raise invalid_manifest(f"{path.name}: skill_denial_mode must be soft or hard", model_id)

        return ModelSpec(
            id=model_id,
            owned_by=owned_by,
            aliases=list(meta.get("aliases") or []),
            notes=meta.get("notes"),
            shared_key_group=meta.get("shared_key_group"),
            upstream=spec.get("upstream"),
            auth_mode=mode,
            key_file=key_file,
            upstream_key_file=upstream_key_file,
            enabled=parse_bool(spec.get("enabled", True), "enabled", model_id),
            max_in_flight=parse_limit(spec.get("max_in_flight"), "max_in_flight", model_id),
            skill_denial_mode=sdm,
            tool_allowlist=list(spec.get("tool_allowlist") or []),
            skill_allowlist=list(spec.get("skill_allowlist") or []),
            denied_prefixes=prefixes,
            read_timeout_seconds=parse_timeout(spec.get("read_timeout_seconds"), "read_timeout_seconds", model_id),
            thinking=spec.get("thinking"),
            catalog_collector=parse_bool(spec.get("catalog_collector", True), "catalog_collector", model_id),
            deployment_endpoint=_optional_url(spec.get("deployment_endpoint")),
            memory=spec.get("memory") if isinstance(spec.get("memory"), str) else None,
        )

    def _read_overrides(self) -> dict[str, Any]:
        path = self.dir / "runtime-overrides.yaml"
        if not path.exists():
            return {"temporary_rules": [], "maintenance": {}, "ignored_denials": []}
        doc = self._yaml(path)
        if doc.get("kind") != "RuntimeOverrides":
            raise invalid_manifest("runtime-overrides.yaml: kind must be RuntimeOverrides")
        spec = doc.get("spec") or {}
        rules = [TemporaryRule(r["model"], r["type"], r["name"], str(r.get("until", "restart"))) for r in (spec.get("temporary_rules") or [])]
        from .writer import parse_bool

        maintenance = {
            m["model"]: parse_bool(m.get("enabled", True), "maintenance.enabled", m.get("model"))
            for m in (spec.get("maintenance") or [])
        }
        ignored = spec.get("ignored_denials") or []
        return {"temporary_rules": rules, "maintenance": maintenance, "ignored_denials": ignored}

    def _read_hard_deny(self) -> dict[str, list[str]]:
        path = self.dir / "hard-deny.yaml"
        if not path.exists():
            return {
                "names": list(DEFAULT_HARD_DENY_NAMES),
                "prefixes": ["mcp_"],
                "skill_names": [],
            }
        doc = self._yaml(path)
        spec = doc.get("spec") or {}
        names = spec["names"] if "names" in spec else list(DEFAULT_HARD_DENY_NAMES)
        prefixes = spec["prefixes"] if "prefixes" in spec else []
        skill_names = spec.get("skill_names")
        if skill_names:
            raise invalid_manifest("hard-deny.yaml: skill identifiers are not subject to hard-deny")
        if any(prefix == "" for prefix in prefixes):
            raise invalid_manifest("hard-deny.yaml: prefixes must not contain an empty string")
        return {
            "names": list(names),
            "prefixes": list(prefixes),
        }

    def _read_gateway_settings(self) -> dict[str, Any]:
        path = self.dir / "gateway.yaml"
        if not path.exists():
            return {
                "known_tool_registry": [],
                "preamble_locator_pattern": DEFAULT_PREAMBLE,
                "catalog_stale_after_seconds": 900,
                "catalog_retention_days": 90,
                "extra": {},
            }
        doc = self._yaml(path)
        spec = doc.get("spec") or {}
        pattern = spec.get("preamble_locator_pattern")
        if not isinstance(pattern, str):
            pattern = DEFAULT_PREAMBLE
        try:
            re.compile(pattern, re.DOTALL)
        except re.error as exc:
            raise invalid_manifest(f"gateway.yaml: preamble_locator_pattern does not compile: {exc}") from exc

        known_fields = {
            "known_tool_registry",
            "preamble_locator_pattern",
            "catalog_stale_after_seconds",
            "catalog_retention_days",
        }
        extra = {k: v for k, v in spec.items() if k not in known_fields}

        def _int_field(name: str, default: int) -> int:
            raw = spec.get(name, default)
            try:
                return int(raw)
            except (TypeError, ValueError) as exc:
                raise invalid_manifest(f"gateway.yaml: {name} must be an integer") from exc

        return {
            "known_tool_registry": list(spec.get("known_tool_registry") or []),
            "preamble_locator_pattern": pattern,
            "catalog_stale_after_seconds": _int_field("catalog_stale_after_seconds", 900),
            "catalog_retention_days": _int_field("catalog_retention_days", 90),
            "extra": extra,
        }

    def _yaml(self, path: Path) -> dict[str, Any]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise invalid_manifest(f"cannot read {path.name}: {exc}") from exc
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise invalid_manifest(f"{path.name}: malformed YAML: {exc}") from exc
        if not isinstance(doc, dict):
            raise invalid_manifest(f"{path.name}: must be a mapping")
        return doc


def audit_warn_bytes() -> int:
    raw = os.environ.get("FLEET_GATEWAY_AUDIT_WARN_BYTES", "104857600")
    try:
        return int(raw)
    except ValueError:
        return 104857600

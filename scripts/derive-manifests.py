#!/usr/bin/env python3
"""Derive gateway model manifests from the VS Code Custom Copilot extension config.

Reads chatLanguageModels.json (the Copilot 'customendpoint' model registry) and
writes fleet-gateway/manifests/models/<id>.yaml for each model.  The gateway's
existing ManifestLoader then loads them declaratively on startup or reload.

No model IDs, URLs, or auth modes are hardcoded here.  This is a generic
transformer: it derives identity and endpoint from the extension config and
merges per-model policy from an optional overrides file.

Usage:
    python3 derive-manifests.py <chatLanguageModels.json> [manifests_dir] [policy-overrides.yaml]

Defaults:
    chatLanguageModels.json  -> required; the Copilot customendpoint registry export
    manifests_dir            -> manifests (repo root)
    policy-overrides.yaml    -> manifests_dir/policy-overrides.yaml (optional)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

API_VERSION = "fleet.virtus/v1"
KIND = "Model"

DEFAULT_AUTH_MODE = "forwarded"
DEFAULT_OWNED_BY = "virtus"


def _strip_chat_path(url: str) -> str:
    """Remove trailing /chat/completions or /v1/chat/completions from an upstream URL."""
    for suffix in ("/chat/completions", "/v1/chat/completions"):
        if url.endswith(suffix):
            return url[: -len(suffix)]
    return url


def _owned_by_from_name(name: str) -> str:
    """Derive a sensible owned_by from the model display name."""
    # Take the trailing parenthetical host/role hint, else the first token.
    if "(" in name and ")" in name:
        inside = name[name.index("(") + 1 : name.index(")")]
        # e.g. "Qwen3.8 Flash Next (C4140)" -> "c4140"
        # e.g. "Qwen3.5-9B Q4_K_M (local CMP, experiment serve)" -> "local-cmp-experiment-serve"
        cleaned = inside.strip().lower().replace(" ", "-")
        cleaned = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in cleaned)
        return cleaned
    return name.split()[0].lower()


def load_extension_config(path: Path) -> list[dict]:
    """Return the list of model entries from chatLanguageModels.json."""
    with path.open(encoding="utf-8") as fh:
        doc = json.load(fh)
    # The file is a list of registry entries; each has a "models" array.
    models: list[dict] = []
    if isinstance(doc, list):
        for entry in doc:
            models.extend(entry.get("models", []))
    elif isinstance(doc, dict):
        models.extend(doc.get("models", []))
    return models


def load_policy_overrides(path: Path | None) -> dict[str, dict]:
    """Return {model_id: {tool_allowlist, skill_allowlist, denied_prefixes, ...}}.

    Reads the overrides from spec.overrides in the policy-overrides.yaml file.
    """
    if path is None or not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    spec = doc.get("spec") or {}
    overrides: dict[str, dict] = {}
    for item in spec.get("overrides", []):
        mid = item.get("id")
        if not mid:
            continue
        overrides[mid] = {
            k: v
            for k, v in item.items()
            if k
            in (
                "tool_allowlist",
                "skill_allowlist",
                "denied_prefixes",
                "auth_mode",
                "enabled",
                "skill_denial_mode",
                "owned_by",
                "key_file",
                "thinking",
                "read_timeout_seconds",
            )
        }
    return overrides


GATEWAY_PREFIX = "http://127.0.0.1:8110/"


def load_endpoints(path: Path) -> dict[str, dict]:
    """Return {model_id: endpoint info} from endpoints.yaml.

    The extension config url now points at the gateway (:8110), so the real
    model backend must come from endpoints.yaml to avoid a routing loop.
    """
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    endpoints: dict[str, dict] = {}
    for mid, info in (doc.get("models") or {}).items():
        if isinstance(info, dict) and info.get("upstream"):
            endpoints[mid] = info
    return endpoints


def _client_url(model: dict) -> str:
    return str(model.get("baseUrl") or model.get("url") or "")


def build_manifest(model: dict, overrides: dict[str, dict], endpoints: dict[str, dict]) -> dict | None:
    """Build a gateway Model manifest from one extension model entry.

    Returns None when the client does not use the gateway and endpoints.yaml
    has no entry. A private endpoints.yaml entry is still written.
    """
    mid = model["id"]
    endpoint = endpoints.get(mid)
    client_url = _client_url(model)
    if endpoint is None and not client_url.startswith(GATEWAY_PREFIX):
        return None
    name = model.get("name") or model.get("displayName") or mid
    upstream = (endpoint or {}).get("upstream") or _strip_chat_path(client_url)

    ovr = overrides.get(mid, {})
    auth_mode = (endpoint or {}).get("auth") or ovr.get("auth_mode", DEFAULT_AUTH_MODE)
    key_file = (endpoint or {}).get("key_file", ovr.get("key_file"))
    if auth_mode == "issued-loopback" and key_file is None:
        raise ValueError(f"issued-loopback auth requires key_file for model {mid}")
    upstream_key = (endpoint or {}).get("upstream_key_file")
    notes = (endpoint or {}).get("note") or f"Derived from chatLanguageModels.json ({name})"

    manifest = {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {
            "id": mid,
            "owned_by": ovr.get("owned_by", _owned_by_from_name(name)),
            "aliases": [],
            "notes": notes,
            "shared_key_group": None,
        },
        "spec": {
            "upstream": upstream,
            "auth": {"mode": auth_mode, "key_file": key_file, "upstream_key_file": upstream_key},
            "enabled": bool(ovr.get("enabled", True)),
            "max_in_flight": None,
            "skill_denial_mode": ovr.get("skill_denial_mode", "soft"),
            "tool_allowlist": list(ovr.get("tool_allowlist", [])),
            "skill_allowlist": list(ovr.get("skill_allowlist", [])),
            "denied_prefixes": list(ovr.get("denied_prefixes", [])),
        },
    }
    if "thinking" in ovr:
        manifest["spec"]["thinking"] = ovr["thinking"]
    if "read_timeout_seconds" in ovr:
        manifest["spec"]["read_timeout_seconds"] = ovr["read_timeout_seconds"]
    return manifest


def build_private_manifest(mid: str, endpoint: dict, overrides: dict[str, dict]) -> dict:
    """Write a private remote model that the client does not point at the gateway."""
    return build_manifest(
        {"id": mid, "name": mid, "baseUrl": endpoint.get("upstream", "")},
        overrides,
        {mid: endpoint},
    )


def write_manifest(manifest: dict, out_dir: Path, *, reset_tools: bool = False) -> None:
    """Write a manifest YAML file named <id>.yaml.

    An existing file keeps its allowlists unless reset_tools is set. A default
    derive must not shrink a live catalog down to policy-overrides.yaml.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    mid = manifest["metadata"]["id"]
    path = out_dir / f"{mid}.yaml"
    if path.exists() and not reset_tools:
        old = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        old_spec = old.get("spec") or {}
        for key in ("tool_allowlist", "skill_allowlist", "denied_prefixes"):
            if key in old_spec:
                manifest["spec"][key] = old_spec[key]
    with path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(manifest, fh, sort_keys=False)


def main() -> int:
    argv = [arg for arg in sys.argv[1:] if arg != "--reset-tools"]
    reset_tools = len(argv) != len(sys.argv) - 1
    config_path = Path(argv[0]) if len(argv) > 0 else Path("chatLanguageModels.json")
    manifests_dir = Path(argv[1]) if len(argv) > 1 else Path("manifests")
    overrides_path = Path(argv[2]) if len(argv) > 2 else manifests_dir / "policy-overrides.yaml"

    if not config_path.exists():
        print(f"error: config not found: {config_path}", file=sys.stderr)
        return 1

    models = load_extension_config(config_path)
    overrides = load_policy_overrides(overrides_path)
    endpoints = load_endpoints(manifests_dir / "endpoints.yaml")
    models_dir = manifests_dir / "models"

    written = 0
    seen: set[str] = set()
    for model in models:
        mid = model.get("id", "")
        if not mid or str(mid).startswith("__provider"):
            continue
        manifest = build_manifest(model, overrides, endpoints)
        if manifest is None:
            print(f"skip {mid}: not a gateway client and not in endpoints.yaml")
            continue
        write_manifest(manifest, models_dir, reset_tools=reset_tools)
        seen.add(mid)
        written += 1
        print(f"wrote {models_dir / f'{manifest["metadata"]["id"]}.yaml'}")

    for mid, endpoint in endpoints.items():
        if mid in seen or not endpoint.get("private"):
            continue
        manifest = build_private_manifest(mid, endpoint, overrides)
        if manifest is None:
            continue
        write_manifest(manifest, models_dir, reset_tools=reset_tools)
        written += 1
        print(f"wrote private {models_dir / f'{mid}.yaml'}")

    print(f"derived {written} model manifests from {config_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

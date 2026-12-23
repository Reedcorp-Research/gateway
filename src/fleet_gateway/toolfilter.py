"""Tool policy filter per functional specification §3.2 and schemas §1.3."""

from __future__ import annotations

from datetime import datetime

from .identity import AliasRegistry, name_allowed
from .manifests import LoadedManifests, ModelSpec


def filter_tools(
    loaded: LoadedManifests,
    spec: ModelSpec,
    tools: list[dict],
    now: datetime,
    restarted_at: datetime,
    registry: AliasRegistry | None = None,
) -> tuple[list[dict], list[str]]:
    """Return (kept tools, denial reasons). Denied tools are removed entirely — no empty schemas.

    The kept tool dict is not renamed. Match is on the canonical id.
    """
    effective = loaded.effective(spec, now, restarted_at)
    kept: list[dict] = []
    reasons: list[str] = []
    for tool in tools:
        name = (tool.get("function") or {}).get("name") or tool.get("name") or ""
        if not str(name).strip():
            reasons.append("malformed_arguments:")
            continue
        if name_allowed(name, effective.tools, registry) and not loaded.tool_is_denied(spec, name, registry):
            kept.append(tool)
        else:
            reasons.append(f"tool_not_allowed:{name}")
    return kept, reasons


def check_history_tools(
    loaded: LoadedManifests,
    spec: ModelSpec,
    messages: list[dict],
    now: datetime,
    restarted_at: datetime,
    registry: AliasRegistry | None = None,
) -> list[str]:
    """§3.2 / §3.7: a history tool call outside the effective allowlist is 400 and not forwarded.

    Returns denial reasons; the caller turns them into `400 history_tool_denied` without
    rewriting the history and without forwarding.
    """
    effective = loaded.effective(spec, now, restarted_at)
    reasons: list[str] = []
    calls_by_id: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                name = (call.get("function") or {}).get("name") or ""
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id:
                    calls_by_id[call_id] = name
                if not name_allowed(name, effective.tools, registry) or loaded.tool_is_denied(spec, name, registry):
                    reasons.append(f"tool_not_allowed:{name}")
        if msg.get("role") == "tool":
            name = msg.get("name") or ""
            if not name:
                call_id = msg.get("tool_call_id")
                name = calls_by_id.get(call_id, "") if isinstance(call_id, str) else ""
            if not str(name).strip():
                reasons.append("malformed_arguments:")
            elif not name_allowed(name, effective.tools, registry) or loaded.tool_is_denied(spec, name, registry):
                reasons.append(f"tool_not_allowed:{name}")
    return reasons

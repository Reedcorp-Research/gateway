"""Deployment-config probing and merging (Model Server Deployment Config API).

The gateway is the policy source of truth. Each model server exposes its own
runtime facts over ``GET /v1/deployment``. This module probes those endpoints,
merges the server facts with the gateway's manifest policy, and returns the
combined descriptor the dashboard renders.

Fail-closed: a probe failure never raises out of :func:`fetch_deployment`. It
returns a descriptor with ``deployment: null`` / ``upstream_reachable: false``
plus the gateway policy subset, so the dashboard still shows policy even when a
model server is down. No secret bytes are ever forwarded.
"""

from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

from .manifests import ModelSpec
from .state import RuntimeState

DEPLOYMENT_SCHEMA_VERSION = 1
PROBE_CONNECT_TIMEOUT = 2.0
PROBE_READ_TIMEOUT = 3.0
AGGREGATE_DEADLINE = 6.0


def deployment_endpoint_for(spec: ModelSpec) -> str | None:
    """Return spec.deployment_endpoint, or None when it is absent."""
    return spec.deployment_endpoint or None


def _unavailable(spec: ModelSpec, state: RuntimeState, primary_id: str, reason: str) -> dict:
    """The same keys as a successful probe, with the server facts absent."""
    return {
        "model_id": spec.id,
        "aliases": list(spec.aliases),
        "upstream": spec.upstream,
        "deployment_endpoint": spec.deployment_endpoint or None,
        "schema_version": None,
        "upstream_reachable": False,
        "probe_error": reason,
        "upstream_model_mismatch": None,
        "latency_ms": None,
        "last_health_ok": state.last_health_ok.get(primary_id),
        "policy_version": state.policy_version,
        "gateway": _gateway_policy_subset(spec, state, primary_id),
        "deployment": None,
    }


def _gateway_policy_subset(spec: ModelSpec, state: RuntimeState, primary_id: str) -> dict:
    loaded = state.current()
    return {
        "auth_mode": spec.auth_mode,
        "key_file": spec.key_file,  # path only
        "upstream_key_file": spec.upstream_key_file,
        "enabled": loaded.is_enabled(spec),
        "max_in_flight": spec.max_in_flight,
        "tool_allowlist": list(spec.tool_allowlist),
        "skill_allowlist": list(spec.skill_allowlist),
        "skill_denial_mode": spec.skill_denial_mode,
        "denied_prefixes": list(spec.denied_prefixes),
        "policy_version": state.policy_version,
    }


def _url_without_query(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _probe_code(exc: BaseException) -> str:
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return "http_status"
    if isinstance(exc, ValueError):
        return "bad_json"
    return "connect_failed"


async def _probe_server(url: str) -> dict | None:
    """One-shot GET to the model server's deployment endpoint. None on failure."""
    timeout = httpx.Timeout(
        connect=PROBE_CONNECT_TIMEOUT,
        read=PROBE_READ_TIMEOUT,
        write=5.0,
        pool=5.0,
    )
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url)
        if resp.status_code != 200:
            raise httpx.HTTPStatusError("deployment probe status", request=resp.request, response=resp)
        try:
            body = resp.json()
        except ValueError as exc:
            raise ValueError("bad_json") from exc
        if not isinstance(body, dict):
            raise ValueError("bad_json")
        return body


async def fetch_deployment(state: RuntimeState, model_id: str) -> dict:
    """Return the merged deployment descriptor for ``model_id`` (primary or alias).

    Uses the TTL cache. On a miss it probes the model server concurrently with a
    hard deadline, merges the result with gateway policy, and caches it. Never
    raises: an unreachable server yields ``deployment: null``.
    """
    loaded = state.current()
    spec = loaded.resolve(model_id)
    if spec is None:
        from .errors import unknown_model

        raise unknown_model(model_id)

    primary_id = state.primary_of_mid(model_id)

    cached = state.deployment_cache_get(primary_id)
    if cached is not None:
        return cached

    url = deployment_endpoint_for(spec)
    if not url:
        merged = _unavailable(spec, state, primary_id, "deployment_endpoint not configured")
        state.deployment_cache_set(primary_id, merged, reachable=False)
        return merged
    started = time.monotonic()
    server_payload: dict | None = None
    reachable = False
    probe_error: str | None = None
    latency_ms: int | None = None
    if url:
        try:
            remaining = AGGREGATE_DEADLINE - (time.monotonic() - started)
            server_payload = await asyncio.wait_for(_probe_server(url), timeout=max(0.2, remaining))
            reachable = server_payload is not None
            latency_ms = int((time.monotonic() - started) * 1000)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
            reachable = False
            probe_error = _probe_code(exc)
            server_payload = None
            logging.getLogger("fleet_gateway").warning(
                "deployment probe failed model=%s code=%s endpoint=%s",
                spec.id,
                probe_error,
                _url_without_query(url),
            )

    if reachable and isinstance(server_payload, dict):
        server_schema = server_payload.get("schema_version")
        if server_schema is not None and server_schema != DEPLOYMENT_SCHEMA_VERSION:
            probe_error = "schema_mismatch"
            reachable = False
            server_payload = None
            logging.getLogger("fleet_gateway").warning(
                "deployment probe schema_mismatch model=%s endpoint=%s",
                spec.id,
                _url_without_query(url),
            )

    # A sidecar that serves a descriptor for a different model is worse than no
    # descriptor: the numbers look valid and belong to another server. Surface it
    # instead of silently trusting the payload.
    reported_id = server_payload.get("model_id") if isinstance(server_payload, dict) else None
    known_ids = {spec.id, *spec.aliases}
    upstream_model_mismatch: str | None = None
    if isinstance(reported_id, str) and reported_id and reported_id not in known_ids:
        upstream_model_mismatch = reported_id
        logging.getLogger("fleet_gateway").warning(
            "deployment model_id mismatch model=%s reported=%s endpoint=%s",
            spec.id,
            reported_id,
            _url_without_query(url),
        )

    last_health_ok = state.last_health_ok.get(primary_id)
    merged: dict = {
        "model_id": spec.id,
        "aliases": list(spec.aliases),
        "upstream": spec.upstream,
        "deployment_endpoint": url,
        "schema_version": server_payload.get("schema_version") if isinstance(server_payload, dict) else None,
        "upstream_reachable": reachable,
        "probe_error": probe_error,
        "upstream_model_mismatch": upstream_model_mismatch,
        "latency_ms": latency_ms,
        "last_health_ok": last_health_ok,
        "policy_version": state.policy_version,
        "gateway": _gateway_policy_subset(spec, state, primary_id),
        "deployment": server_payload,
    }

    state.deployment_cache_set(primary_id, merged, reachable)
    return merged


async def fetch_deployments(state: RuntimeState, model_ids: list[str]) -> list[dict]:
    """Fetch merged descriptors for many ids concurrently, within one deadline.

    Each individual probe is bounded; the whole batch is bounded by
    :data:`AGGREGATE_DEADLINE` so one slow upstream cannot stall the response.
    Failures for one model do not affect the others.
    """
    started = time.monotonic()

    async def _one(mid: str) -> dict:
        remaining = AGGREGATE_DEADLINE - (time.monotonic() - started)
        if remaining <= 0:
            loaded = state.current()
            spec = loaded.resolve(mid)
            if spec is None:
                from .errors import unknown_model

                raise unknown_model(mid)
            primary_id = state.primary_of_mid(mid)
            return state.deployment_cache_get(primary_id) or _unavailable(spec, state, primary_id, "aggregate deadline exceeded")
        try:
            return await asyncio.wait_for(fetch_deployment(state, mid), timeout=max(0.2, remaining))
        except Exception as exc:  # noqa: BLE001 - one bad model must not fail the batch
            loaded = state.current()
            spec = loaded.resolve(mid)
            if spec is None:
                return {
                    "model_id": mid,
                    "aliases": [],
                    "upstream": None,
                    "deployment_endpoint": None,
                    "schema_version": None,
                    "upstream_reachable": False,
                    "probe_error": _probe_code(exc),
                    "latency_ms": None,
                    "last_health_ok": None,
                    "policy_version": state.policy_version,
                    "gateway": None,
                    "deployment": None,
                }
            return _unavailable(spec, state, state.primary_of_mid(mid), _probe_code(exc))

    return list(await asyncio.gather(*[_one(mid) for mid in model_ids]))

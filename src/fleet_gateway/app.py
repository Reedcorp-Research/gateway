"""Fleet Gateway ASGI app (functional specification §3, schemas §2).

Loopback-only. Chat path: POST /v1/chat/completions with stream: true.
Admin surface: the endpoints in schemas §2 that the management UI calls.
The gateway writes the manifests it loads; the UI is a client of these endpoints.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)

from . import bundle, writer
from .audit import AuditLog
from .auth import check_forwarded, check_issued_loopback, normalize_bearer_line, read_bearer
from .capture import CaptureLog
from .catalog import Catalog
from .errors import (
    GatewayError,
    history_tool_denied,
    invalid_manifest,
    model_busy,
    reload_in_progress,
    rotation_failed,
    skill_denied,
    stream_unsupported,
    upstream_error,
    upstream_unavailable,
)
from .mistral5_thinking import apply_mistral5_thinking
from .paths import state_dir
from .payload_remediation import apply as apply_remediation
from .payload_remediation import fail_closed_reduce
from .payload_remediation import plan as plan_remediation
from .qwen4_thinking import apply_qwen4_thinking
from .qwen35_memory import QWEN35_MODEL, inject_qwen35_memory
from .qwen35_thinking import READ_TIMEOUT_SECONDS, apply_qwen35_thinking
from .sanitizer import SanitizedStream
from .skillfilter import filter_skills
from .state import RuntimeState, utcnow
from .toolfilter import check_history_tools, filter_tools


def _payload_sha(messages, tools) -> str:
    body = {
        "messages": [{"role": m.get("role"), "content": m.get("content")} for m in messages or [] if isinstance(m, dict)],
        "tools": [((t.get("function") or {}).get("name") if isinstance(t, dict) else None) for t in tools or []],
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


RELOAD_WAIT_SECONDS = 0.2
HEALTH_TIMEOUT_SECONDS = 2.0


def _tail_lines(path: Path, lines: int) -> str:
    """Read the last ``lines`` newlines from the end in 64 KiB blocks."""
    block = 64 * 1024
    with path.open("rb") as fh:
        fh.seek(0, 2)
        pos = fh.tell()
        buf = b""
        while pos > 0 and buf.count(b"\n") <= lines:
            take = min(block, pos)
            pos -= take
            fh.seek(pos)
            buf = fh.read(take) + buf
    text = buf.decode("utf-8", errors="replace")
    kept = text.splitlines()[-lines:]
    return "\n".join(kept) + ("\n" if kept else "")


def smoke_error(status: int) -> str:
    """Map an upstream status to the smoke error code."""
    if status in (401, 403):
        return "upstream_auth_unavailable"
    return "upstream_error"


@dataclass
class AuditContext:
    request_id: str
    client_request_id: str | None
    prompt_filter_mode: str
    reasons: list[str]
    skills_removed: list[str]
    skill_hard: bool = False
    stripped: list[dict] | None = None
    warnings: list[str] | None = None
    bytes_removed: dict | None = None
    sha_before: str | None = None
    sha_after: str | None = None
    memory_error: str | None = None


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """§1.1: if two files claim the same id or alias the gateway refuses to start."""
    state = app.state.gateway
    try:
        state.load()
        state.load_durable_events()
        state.drop_restart_rules()
        loaded = state.current()
        keep = set()
        for spec in loaded.models.values():
            keep.update(spec.tool_allowlist)
            keep.update(spec.skill_allowlist)
        catalog = getattr(app.state, "catalog", None)
        if catalog is not None:
            catalog.prune(loaded.catalog_retention_days, keep)
        capture = getattr(app.state, "capture", None)
        if capture is not None:
            threading.Thread(target=capture.backfill_request_index, name="capture-index", daemon=True).start()
        rollup = getattr(app.state, "usage_rollup", None)
        if rollup is not None:
            rollup.load()
            rollup.backfill(app.state.audit.path, list(loaded.gateway_extra.get("cost_comparisons") or []))
    except GatewayError as exc:
        print(f"fleet-gateway: refusing to start, {exc.code}: {exc.message}")
        raise
    probe_task: asyncio.Task | None = None
    if os.environ.get("FLEET_GATEWAY_WORKER") == "1" and "FLEET_GATEWAY_HEALTH_PROBE" not in os.environ:
        os.environ["FLEET_GATEWAY_HEALTH_PROBE"] = "1"
    if os.environ.get("FLEET_GATEWAY_HEALTH_PROBE") == "1":
        probe_task = asyncio.create_task(_health_probe_loop(state))
    try:
        yield
    finally:
        if probe_task is not None:
            probe_task.cancel()
    catalog = getattr(app.state, "catalog", None)
    if catalog is not None:
        catalog.close()


def create_app(manifests_dir: Path, audit_path: Path, capture_path: Path | None = None) -> FastAPI:
    app = FastAPI(title="Fleet Gateway", docs_url=None, redoc_url=None, lifespan=_lifespan)
    metrics_path = Path(os.environ.get("FLEET_GATEWAY_METRICS", state_dir() / "metrics.jsonl"))
    state = RuntimeState(manifests_dir, metrics_path)
    audit = AuditLog(audit_path)
    catalog = Catalog(None, audit_path)
    capture = CaptureLog(capture_path or audit_path.parent / "capture.jsonl")
    from .usage_rollup import UsageRollup

    rollup = UsageRollup(audit_path.parent / "usage-daily.jsonl")
    state.audit = audit
    app.state.gateway = state
    app.state.audit = audit
    app.state.usage_rollup = rollup
    app.state.catalog = catalog
    app.state.capture = capture
    reload_lock = asyncio.Lock()
    reload_guard = threading.Lock()

    def _read_admin_token() -> str | None:
        """Read the admin bearer token from the configured token file.

        Returns None when the file is missing or unreadable.
        """
        path = os.environ.get("FLEET_GATEWAY_ADMIN_TOKEN_FILE")
        if not path:
            return None
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError:
            return None
        # One line, stripped of a single trailing newline.
        return raw.rstrip("\n")

    admin_token = _read_admin_token()

    @app.middleware("http")
    async def admin_loopback(request: Request, call_next):
        """Admin is loopback-only and requires the admin bearer token.

        Both the loopback host check and the bearer check must pass.
        ``testclient`` does not skip the token check.
        """
        if request.url.path.startswith("/admin"):
            host = ((request.client.host if request.client else "") or "").lower()
            if host.startswith("::ffff:"):
                host = host[7:]
            if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
                return JSONResponse(
                    {"error": {"code": "admin_unauthenticated", "message": "admin is loopback-only"}},
                    status_code=403,
                )
            if admin_token is None:
                return JSONResponse(
                    {"error": {"code": "admin_unauthenticated", "message": "admin token is not configured"}},
                    status_code=403,
                )
            given = request.headers.get("authorization") or ""
            if not given.startswith("Bearer "):
                return JSONResponse(
                    {"error": {"code": "admin_unauthenticated", "message": "missing admin bearer"}},
                    status_code=403,
                )
            if not hmac.compare_digest(given.encode(), f"Bearer {admin_token}".encode()):
                return JSONResponse(
                    {"error": {"code": "admin_unauthenticated", "message": "wrong admin bearer"}},
                    status_code=403,
                )
        return await call_next(request)

    @app.exception_handler(GatewayError)
    async def gateway_error(_request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=exc.body())

    async def json_body(request: Request) -> dict:
        """A JSON object body. A bad body is 400 and never reaches slot acquisition."""
        try:
            parsed = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise invalid_manifest("request body is not JSON") from exc
        if not isinstance(parsed, dict):
            raise invalid_manifest("request body must be an object")
        return parsed

    async def acquire_chat_slot() -> bool:
        """§2.1: new requests wait at most 200 ms for the policy snapshot; on timeout §3.1 gives 503.

        A request which waited out the 200 ms gets 503 reload_timeout and does not run on a half-published policy.
        """
        try:
            await asyncio.wait_for(reload_lock.acquire(), timeout=RELOAD_WAIT_SECONDS)
            return True
        except TimeoutError:
            return False

    def error_response(exc: GatewayError, model: str | None = None) -> JSONResponse:
        body = exc.body()
        if model and "model" not in body["error"]:
            body["error"]["model"] = model
        return JSONResponse(status_code=exc.status, content=body)

    def policy_guard() -> JSONResponse | None:
        """Take the reload guard before the reload lock; 409 when a reload is already running."""
        if not reload_guard.acquire(blocking=False):
            return error_response(reload_in_progress())
        return None

    async def audit_write(rec: dict) -> None:
        rec.setdefault("request_id", audit.new_request_id())
        rec.setdefault("timestamp", utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
        try:
            await asyncio.to_thread(audit.write, rec)
        except OSError:
            logging.getLogger("fleet_gateway").warning("audit write failed")

    async def capture_write(request_id: str, direction: str, payload: dict) -> None:
        try:
            await asyncio.to_thread(capture.write, request_id, direction, payload)
        except OSError:
            logging.getLogger("fleet_gateway").warning(
                "capture write failed request_id=%s direction=%s",
                request_id,
                direction,
            )

    # --- chat path -------------------------------------------------------

    @app.get("/v1/models")
    async def models() -> JSONResponse:
        loaded = state.current()
        data = []
        for mid, spec in sorted(loaded.models.items()):
            data.append({"id": mid, "object": "model", "owned_by": spec.owned_by})
        return JSONResponse({"object": "list", "data": data})

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        # §2.1: new requests block until the reload completes, at most 200 ms.
        if not await acquire_chat_slot():
            from .errors import reload_timeout

            return error_response(reload_timeout())
        try:
            loaded = state.current()
        except GatewayError as exc:
            reload_lock.release()
            return error_response(exc)
        reload_lock.release()
        if getattr(app.state, "shutting_down", False):
            from .errors import reload_timeout

            return error_response(reload_timeout())

        body = await json_body(request)
        model_id = body.get("model", "")
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            state.record(model_id, "denied", metric="request")
            await audit_write(
                {
                    "model": model_id,
                    "decision": "denied",
                    "denial_reasons": ["unknown_model"],
                    "auth_mode": None,
                    "prompt_filter_mode": "passthrough",
                }
            )
            return error_response(unknown_model(model_id))

        if body.get("stream") is not True:
            return error_response(stream_unsupported(), model_id)

        if not spec.upstream:
            state.record(spec.id, "denied", metric="upstream")
            await audit_write(
                {
                    "model": spec.id,
                    "endpoint": None,
                    "decision": "denied",
                    "denial_reasons": ["upstream_unavailable"],
                    "auth_mode": spec.auth_mode,
                    "prompt_filter_mode": "passthrough",
                    "effective_allowlist": loaded.effective(spec, utcnow(), state.restarted_at).as_object(),
                }
            )
            return error_response(upstream_unavailable(spec.id))

        if not loaded.is_enabled(spec):
            from .errors import model_disabled

            state.record(spec.id, "denied", metric="request")
            await audit_write(
                {
                    "model": spec.id,
                    "endpoint": spec.upstream,
                    "decision": "denied",
                    "denial_reasons": ["model_disabled"],
                    "auth_mode": spec.auth_mode,
                    "prompt_filter_mode": "passthrough",
                    "effective_allowlist": loaded.effective(spec, utcnow(), state.restarted_at).as_object(),
                }
            )
            return error_response(model_disabled(spec.id))

        slot_held = False
        if not state.acquire_slot(spec.id, spec.max_in_flight):
            state.record(spec.id, "denied", metric="request")
            await audit_write(
                {
                    "model": spec.id,
                    "endpoint": spec.upstream,
                    "decision": "denied",
                    "denial_reasons": ["model_busy"],
                    "auth_mode": spec.auth_mode,
                    "prompt_filter_mode": "passthrough",
                    "effective_allowlist": loaded.effective(spec, utcnow(), state.restarted_at).as_object(),
                }
            )
            return error_response(model_busy(spec.id))
        slot_held = True

        try:
            authorization = request.headers.get("Authorization")
            client_request_id = request.headers.get("X-Request-ID")

            try:
                headers = {"Accept": "text/event-stream"}
                if spec.auth_mode == "forwarded":
                    headers["Authorization"] = check_forwarded(spec, authorization)
                else:
                    check_issued_loopback(spec, authorization)
                    if spec.upstream_key_file:
                        headers["Authorization"] = read_bearer(spec.upstream_key_file)
            except GatewayError as exc:
                state.record(spec.id, "denied", metric="request")
                await audit_write(
                    {
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": ["upstream_auth_unavailable"],
                        "auth_mode": spec.auth_mode,
                        "prompt_filter_mode": "passthrough",
                        "client_request_id": client_request_id,
                        "effective_allowlist": loaded.effective(spec, utcnow(), state.restarted_at).as_object(),
                    }
                )
                return error_response(exc, spec.id)

            now = utcnow()
            messages = body.get("messages") or []
            if not isinstance(messages, list):
                state.record(spec.id, "denied", metric="request")
                await audit_write(
                    {
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": ["invalid_manifest"],
                        "auth_mode": spec.auth_mode,
                        "prompt_filter_mode": "passthrough",
                    }
                )
                return error_response(invalid_manifest("messages must be a list", spec.id), spec.id)
            for entry in messages:
                if not isinstance(entry, dict):
                    state.record(spec.id, "denied", metric="request")
                    await audit_write(
                        {
                            "model": spec.id,
                            "endpoint": spec.upstream,
                            "decision": "denied",
                            "denial_reasons": ["invalid_manifest"],
                            "auth_mode": spec.auth_mode,
                            "prompt_filter_mode": "passthrough",
                        }
                    )
                    return error_response(invalid_manifest("messages must be a list", spec.id), spec.id)
            history_reasons = check_history_tools(loaded, spec, messages, now, state.restarted_at, catalog.registry)
            if history_reasons:
                state.record(spec.id, "denied", metric="request")
                await audit_write(
                    {
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": history_reasons,
                        "auth_mode": spec.auth_mode,
                        "prompt_filter_mode": "passthrough",
                        "client_request_id": client_request_id,
                        "effective_allowlist": loaded.effective(spec, now, state.restarted_at).as_object(),
                    }
                )
                return error_response(history_tool_denied(spec.id, history_reasons[0]), spec.id)

            request_id = audit.new_request_id()
            await capture_write(request_id, "request", body)

            # Memory injection runs before remediation so a memory chunk is subject to
            # both the XML strip and the marker strip.
            memory_error: str | None = None
            if spec.memory == "qwen35" or spec.id == QWEN35_MODEL:
                injection = await inject_qwen35_memory(
                    QWEN35_MODEL if spec.memory == "qwen35" else spec.id,
                    messages,
                )
                memory_error = injection.error
                messages = injection.messages
                state.memory_last_error = injection.error if injection.error is not None else None
                await capture_write(
                    request_id,
                    "memory_injection",
                    {
                        "query": injection.query,
                        "chunks": injection.chunks,
                        "inserted": injection.inserted,
                        "chunk_count": len(injection.chunks),
                        "error": injection.error,
                    },
                )

            stripped: list[dict] = []
            warnings: list[str] = []
            bytes_removed = {"skills": 0, "tools": 0, "mcp": 0}
            tools_in = body.get("tools") if "tools" in body else None
            planned = None
            try:
                planned = plan_remediation(
                    messages,
                    tools_in,
                    loaded.known_tool_registry,
                    loaded.preamble_locator_pattern,
                )
            except Exception:
                logging.getLogger("fleet_gateway").exception("plan failed")
                reduced = fail_closed_reduce(messages, tools_in)
                messages = reduced.messages
                tools_in = None
                stripped = reduced.stripped
                warnings = reduced.warnings
                planned = None
            if planned is not None and spec.catalog_collector:
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(catalog.upsert_items, planned.catalog_items),
                        timeout=0.2,
                    )
                except Exception:
                    warnings.append("catalog_upsert_failed")
                    logging.getLogger("fleet_gateway").warning(
                        "catalog upsert failed model=%s request_id=%s",
                        spec.id,
                        request_id,
                    )
            if planned is not None:
                try:
                    eff = loaded.effective(spec, now, state.restarted_at)
                    remediated = apply_remediation(
                        planned,
                        eff.skills,
                        eff.tools,
                        lambda _norm, raw, loaded=loaded, spec=spec: loaded.tool_is_denied(spec, raw, catalog.registry),
                        None,
                        loaded.preamble_locator_pattern,
                        loaded.known_tool_registry,
                        catalog.registry,
                    )
                    messages = remediated.messages
                    if remediated.tools is not None:
                        tools_in = remediated.tools
                    stripped = remediated.stripped
                    warnings = list(warnings) + list(remediated.warnings)
                    bytes_removed = remediated.bytes_removed
                except Exception:
                    logging.getLogger("fleet_gateway").exception("apply failed")
                    reduced = fail_closed_reduce(messages, tools_in)
                    messages = reduced.messages
                    tools_in = None
                    stripped = reduced.stripped
                    warnings = reduced.warnings

            tools, tool_reasons = filter_tools(loaded, spec, tools_in or [], now, state.restarted_at, catalog.registry)
            messages, skills_removed, prompt_mode = filter_skills(loaded, spec, messages, now, state.restarted_at)
            skill_reasons = [f"skill_denied:{s}" for s in skills_removed] if skills_removed and spec.skill_denial_mode == "hard" else []
            reasons = tool_reasons + skill_reasons
            if skill_reasons:
                state.release_slot(spec.id)
                state.record(spec.id, "denied", metric="policy")
                await audit_write(
                    {
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": skill_reasons,
                        "auth_mode": spec.auth_mode,
                        "prompt_filter_mode": prompt_mode,
                        "client_request_id": client_request_id,
                        "skills_removed": skills_removed,
                        "effective_allowlist": loaded.effective(spec, now, state.restarted_at).as_object(),
                    }
                )
                return error_response(skill_denied(spec.id, names=skills_removed))
            payload = dict(body)
            payload["model"] = spec.id
            payload["messages"] = messages
            if "tools" in body or tools_in is not None:
                if tools_in is None and "tools" in body:
                    payload.pop("tools", None)
                else:
                    payload["tools"] = tools
            stream_options = dict(payload.get("stream_options") or {})
            stream_options["include_usage"] = True
            payload["stream_options"] = stream_options
            if spec.thinking == "qwen35":
                payload, effort_reasons = apply_qwen35_thinking(payload, force=True)
                if effort_reasons:
                    reasons = list(reasons) + effort_reasons
            elif spec.thinking == "qwen4":
                try:
                    payload, effort_reasons = apply_qwen4_thinking(payload, spec.id)
                except GatewayError as exc:
                    state.release_slot(spec.id)
                    slot_held = False
                    state.record(spec.id, "denied", metric="request")
                    await audit_write(
                        {
                            "model": spec.id,
                            "endpoint": spec.upstream,
                            "decision": "denied",
                            "denial_reasons": [exc.code],
                            "auth_mode": spec.auth_mode,
                            "prompt_filter_mode": prompt_mode,
                            "client_request_id": client_request_id,
                        }
                    )
                    return error_response(exc, spec.id)
                reasons = list(reasons) + effort_reasons
            elif spec.thinking == "mistral5":
                payload, effort_reasons = apply_mistral5_thinking(payload)
                reasons = list(reasons) + effort_reasons
            ctx = AuditContext(
                request_id,
                client_request_id,
                prompt_mode,
                list(reasons),
                skills_removed,
                skill_hard=bool(skill_reasons),
                stripped=stripped,
                warnings=warnings,
                bytes_removed=bytes_removed,
                sha_before=_payload_sha(body.get("messages") or [], body.get("tools")),
                sha_after=_payload_sha(messages, tools),
                memory_error=memory_error,
            )
            if "parse_region_failed" in warnings:
                state.remediation["gateway_parse_region_failed_total"] += 1
            if "strip_pass_failed" in warnings:
                state.remediation["gateway_strip_message_failed_total"] += 1
                state.remediation["gateway_strip_pass_failed_total"] += 1
            if "catalog_upsert_failed" in warnings:
                state.remediation["gateway_catalog_upsert_failed_total"] += 1
            if "preamble_locator_miss" in warnings:
                state.remediation["gateway_preamble_locator_miss_total"] += 1
            for key in ("skills", "tools", "mcp"):
                state.remediation["gateway_bytes_removed_total"][key] += int(bytes_removed.get(key) or 0)
            await capture_write(request_id, "filtered_request", payload)
            # The stream holds the slot until the body finishes, including a
            # client disconnect. Releasing here would free max_in_flight at header time.
            slot_held = False
            return await stream_upstream(state, audit, spec, payload, headers, ctx, loaded, now)
        finally:
            if slot_held:
                state.release_slot(spec.id)

    async def stream_upstream(state, audit, spec, payload, headers, ctx, loaded, now):
        sanitizer = SanitizedStream(loaded, spec, now, state.restarted_at, catalog.registry)
        url = f"{spec.upstream.rstrip('/')}/chat/completions"
        read_timeout = spec.read_timeout_seconds or (READ_TIMEOUT_SECONDS if spec.thinking == "qwen35" else 120.0)
        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=read_timeout, write=30.0, pool=5.0))
        released = False
        handed_off = False

        def release_once() -> None:
            nonlocal released
            if released:
                return
            released = True
            state.release_slot(spec.id)

        try:
            try:
                resp = await client.send(
                    client.build_request("POST", url, json=payload, headers=headers),
                    stream=True,
                )
            except httpx.HTTPError:
                await client.aclose()
                state.last_probe_latency[spec.id] = None
                state.last_probe_error[spec.id] = "upstream_unavailable"
                state.record(spec.id, "denied", metric="upstream")
                await audit_write(
                    {
                        "request_id": ctx.request_id,
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": ["upstream_unavailable"],
                        "prompt_filter_mode": ctx.prompt_filter_mode,
                        "auth_mode": spec.auth_mode,
                        "client_request_id": ctx.client_request_id,
                    }
                )
                return error_response(upstream_unavailable(spec.id, message="Upstream did not accept a connection"))
            if resp.status_code != 200:
                await resp.aread()
                await resp.aclose()
                await client.aclose()
                logging.getLogger("fleet_gateway").warning("upstream status=%s model=%s", resp.status_code, spec.id)
                state.last_probe_latency[spec.id] = None
                state.last_probe_error[spec.id] = smoke_error(resp.status_code)
                state.record(spec.id, "denied", metric="upstream")
                await audit_write(
                    {
                        "request_id": ctx.request_id,
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": ["upstream_error"],
                        "prompt_filter_mode": ctx.prompt_filter_mode,
                        "auth_mode": spec.auth_mode,
                        "client_request_id": ctx.client_request_id,
                    }
                )
                return error_response(upstream_error(spec.id, status=resp.status_code))

            content_type = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in content_type:
                raw = await resp.aread()
                await resp.aclose()
                await client.aclose()
                await capture_write(
                    ctx.request_id,
                    "response",
                    {"body": raw.decode("utf-8", errors="replace")},
                )
                state.record(spec.id, "denied", metric="upstream")
                await audit_write(
                    {
                        "request_id": ctx.request_id,
                        "model": spec.id,
                        "endpoint": spec.upstream,
                        "decision": "denied",
                        "denial_reasons": ["upstream_error"],
                        "prompt_filter_mode": ctx.prompt_filter_mode,
                        "auth_mode": spec.auth_mode,
                        "client_request_id": ctx.client_request_id,
                    }
                )
                return error_response(upstream_error(spec.id))

            async def gen():
                last_finish = None
                usage_obj = None
                try:
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        await capture_write(ctx.request_id, "response", {"line": line})
                        for item in sanitizer.feed(line) or []:
                            yield f"{item}\n\n"
                        try:
                            parsed = json.loads(line[5:].strip())
                            finish = (parsed.get("choices") or [{}])[0].get("finish_reason")
                            if finish:
                                last_finish = finish
                            if isinstance(parsed, dict) and isinstance(parsed.get("usage"), dict):
                                usage_obj = parsed["usage"]
                        except (json.JSONDecodeError, IndexError, TypeError):
                            pass
                    if not sanitizer.decided:
                        for item in sanitizer.end_lines("data: [DONE]"):
                            yield f"{item}\n\n"
                    decision, extra = sanitizer.finish(last_finish)
                    # tool_not_allowed on a kept response stays an audit reason.
                    # denied is reserved for malformed_arguments with nothing left,
                    # and for a hard skill denial.
                    if ctx.skill_hard:
                        decision = "denied"
                    reasons = list(dict.fromkeys(list(ctx.reasons) + extra))
                    if ctx.memory_error:
                        reasons = list(reasons) + ["memory_retrieve_failed"]
                    from .tokens import priced_token_counts, text_token_counts

                    prompt_text, completion_text, usage_inconsistent = text_token_counts(usage_obj)
                    _prompt, cached_prompt, completion_billed, priced_inconsistent = priced_token_counts(usage_obj)
                    usage_inconsistent = usage_inconsistent or priced_inconsistent
                    usage_state = "missing" if usage_obj is None else "present"
                    if decision == "denied":
                        state.record(
                            spec.id,
                            "denied",
                            metric="policy",
                            prompt_text_tokens=prompt_text,
                            completion_text_tokens=completion_text,
                            cached_prompt_tokens=cached_prompt,
                            completion_billed_tokens=completion_billed,
                            usage_state=usage_state,
                        )
                    else:
                        state.record(
                            spec.id,
                            "allow",
                            prompt_text_tokens=prompt_text,
                            completion_text_tokens=completion_text,
                            cached_prompt_tokens=cached_prompt,
                            completion_billed_tokens=completion_billed,
                            usage_state=usage_state,
                        )
                    token_fields = {
                        "prompt_text_tokens": prompt_text,
                        "cached_prompt_tokens": cached_prompt,
                        "completion_text_tokens": completion_text,
                        "completion_billed_tokens": completion_billed,
                    }
                    if usage_obj is None:
                        token_fields["usage_missing"] = True
                    if usage_inconsistent:
                        token_fields["usage_inconsistent"] = True
                    if usage_state == "present":
                        await asyncio.to_thread(
                            rollup.add,
                            request_id=ctx.request_id,
                            model=spec.id,
                            prompt=prompt_text,
                            cached=cached_prompt,
                            completion=completion_billed,
                            completion_text=completion_text,
                            comparisons=list(state.current().gateway_extra.get("cost_comparisons") or []),
                        )
                    await audit_write(
                        {
                            "request_id": ctx.request_id,
                            "client_request_id": ctx.client_request_id,
                            "model": spec.id,
                            **token_fields,
                            "endpoint": spec.upstream,
                            "decision": decision,
                            "denial_reasons": reasons,
                            "prompt_filter_mode": ctx.prompt_filter_mode,
                            "skills_removed": ctx.skills_removed,
                            "payload_stripped": ctx.stripped or None,
                            "payload_warnings": list(dict.fromkeys(ctx.warnings or [])),
                            "bytes_removed": ctx.bytes_removed,
                            "payload_sha256_before": ctx.sha_before,
                            "payload_sha256_after": ctx.sha_after,
                            "effective_allowlist": sanitizer.loaded.effective(spec, utcnow(), state.restarted_at).as_object(),
                            "auth_mode": spec.auth_mode,
                            "test_auth": False,
                        }
                    )
                finally:
                    await resp.aclose()
                    await client.aclose()
                    release_once()

            handed_off = True
            from starlette.background import BackgroundTask

            return StreamingResponse(
                gen(),
                media_type="text/event-stream",
                background=BackgroundTask(release_once),
            )
        finally:
            if not handed_off:
                release_once()

    # --- admin surface (schemas §2) ------------------------------------

    def reload_response() -> dict:
        loaded = state.current()
        return {
            "status": "reloaded",
            "models": len(loaded.models),
            "temporary_rules": len(loaded.temporary_rules),
            "policy_version": state.policy_version,
            "timestamp": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    @app.post("/admin/reload")
    async def reload():
        if not reload_guard.acquire(blocking=False):
            return error_response(reload_in_progress())
        await reload_lock.acquire()
        try:
            delay = float(os.environ.get("FLEET_GATEWAY_RELOAD_DELAY", "0") or 0)
            if delay:
                await asyncio.sleep(delay)
            try:
                state.load()
            except GatewayError as exc:
                return error_response(exc)
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.get("/admin/health")
    async def health():
        loaded = state.current()
        models = []
        for mid, spec in sorted(loaded.models.items()):
            primary = state.primary_of_mid(mid)
            last_ok = state.last_health_ok.get(primary) or None
            models.append(
                {
                    "id": mid,
                    "enabled": loaded.is_enabled(spec),
                    "upstream": spec.upstream,
                    "auth_mode": spec.auth_mode,
                    "last_health_ok": last_ok,
                    "last_probe_error": state.last_probe_error.get(primary),
                    "in_flight": state.in_flight.get(primary, 0),
                    "max_in_flight": spec.max_in_flight,
                }
            )
        metrics = state.snapshot_metrics()
        m1 = metrics["1h"]
        m24 = metrics["24h"]
        return JSONResponse(
            {
                "gateway": state.gateway_state,
                "catalog_status": catalog.status(),
                "catalog_error": catalog.open_error,
                "memory_last_error": state.memory_last_error,
                "uptime_seconds": state.uptime_seconds(),
                "policy_version": state.policy_version,
                "requests_1h": m1["requests"],
                "denials_1h": m1["denials"],
                "upstream_errors_1h": m1["upstream_errors"],
                "request_errors_1h": m1["request_errors"],
                "requests_24h": m24["requests"],
                "denials_24h": m24["denials"],
                "upstream_errors_24h": m24["upstream_errors"],
                "request_errors_24h": m24["request_errors"],
                "models": models,
                "ignored_denials": loaded.ignored_denials,
                "test_auth_blocked": state.test_auth_blocked,
                "restarted_at": state.restarted_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "last_load_error": state.last_load_error,
                "last_load_ok": state.last_load_ok,
            }
        )

    def audit_records(
        model=None,
        decision=None,
        since=None,
        until=None,
        limit=100,
        surface=None,
        request_id=None,
    ):
        return audit.query(model, decision, since, until, limit, surface, request_id)

    @app.get("/admin/audit")
    async def admin_audit(
        model: str | None = None,
        decision: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        surface: str | None = None,
        request_id: str | None = None,
    ):
        records, truncated = await asyncio.to_thread(audit_records, model, decision, since, until, limit, surface, request_id)
        return JSONResponse({"records": records, "truncated": truncated})

    @app.get("/admin/audit/export")
    async def admin_audit_export(
        model: str | None = None,
        decision: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
    ):
        records, _ = await asyncio.to_thread(audit_records, model, decision, since, until, limit)
        return JSONResponse(records)

    @app.get("/admin/tokens")
    async def admin_tokens(since: str | None = None, until: str | None = None):
        from .tokens import empty_token_bucket

        loaded = state.current()
        model_ids = sorted(loaded.models)
        if since or until:
            by_model, truncated = await asyncio.to_thread(audit.sum_tokens, since, until)
            rows = []
            for mid in model_ids:
                rows.append({"id": mid, **(by_model.pop(mid, empty_token_bucket()))})
            for mid in sorted(by_model):
                rows.append({"id": mid, **by_model[mid]})
            fleet = empty_token_bucket()
            for row in rows:
                for key in fleet:
                    fleet[key] += row[key]
            return JSONResponse({"source": "audit", "truncated": truncated, "fleet": fleet, "models": rows})
        snap = rollup.snapshot(model_ids)
        return JSONResponse(
            {
                "source": "durable",
                "fleet": snap["fleet"],
                "models": snap["models"],
                "savings": snap["savings"],
            }
        )

    @app.get("/admin/usage-daily")
    async def admin_usage_daily():
        return JSONResponse({"lines": rollup.lines()})

    @app.get("/admin/audit/usage")
    async def admin_audit_usage():
        from .manifests import audit_warn_bytes

        return JSONResponse(audit.usage(audit_warn_bytes()))

    @app.post("/admin/audit/cleanup")
    async def admin_audit_cleanup(request: Request):
        body = await json_body(request)
        try:
            older_than_days = int(body.get("older_than_days", 7))
        except (TypeError, ValueError):
            from .errors import invalid_manifest

            return error_response(invalid_manifest("older_than_days must be a positive integer"))
        if older_than_days < 1:
            from .errors import invalid_manifest

            return error_response(invalid_manifest("older_than_days must be a positive integer"))
        removed, freed = audit.cleanup(older_than_days)
        return JSONResponse({"removed_files": removed, "freed_bytes": freed})

    @app.get("/admin/policy/export")
    async def policy_export():
        loaded = state.current()
        text = bundle.policy_export_text(loaded, utcnow(), state.restarted_at)
        return PlainTextResponse(text, media_type="application/yaml")

    @app.get("/admin/bundle/export")
    async def bundle_export():
        if not reload_guard.acquire(blocking=False):
            return error_response(reload_in_progress())
        await reload_lock.acquire()
        try:
            now = utcnow()
            try:
                raw = bundle.export_bytes(state, catalog, now, now)
            except GatewayError as exc:
                return error_response(exc)
            stamp = now.strftime("%Y%m%dT%H%M%SZ")
            return Response(
                content=raw,
                media_type="application/x-tar",
                headers={"Content-Disposition": f'attachment; filename="fleet-gateway-bundle-{stamp}.tar"'},
            )
        finally:
            reload_lock.release()
            reload_guard.release()

    async def _bundle_body(request: Request) -> tuple[bytes, dict]:
        raw = await request.body()
        if not raw:
            raise bundle.bundle_rejected("bundle file is required")
        path_map: dict[str, str] = {}
        raw_map = request.headers.get("x-path-map") or ""
        if raw_map:
            try:
                parsed = json.loads(raw_map)
            except json.JSONDecodeError as exc:
                raise bundle.bundle_rejected("path_map is not JSON") from exc
            if not isinstance(parsed, dict):
                raise bundle.bundle_rejected("path_map must be an object")
            path_map = {str(key): str(value) for key, value in parsed.items()}
        return raw, path_map

    @app.post("/admin/bundle/preview")
    async def bundle_preview(request: Request):
        await reload_lock.acquire()
        try:
            try:
                raw, _path_map = await _bundle_body(request)
                return JSONResponse(bundle.preview_bundle(raw, state, catalog))
            except GatewayError as exc:
                return error_response(exc)
        finally:
            reload_lock.release()

    @app.post("/admin/bundle/import")
    async def bundle_import(request: Request):
        if not reload_guard.acquire(blocking=False):
            return error_response(reload_in_progress())
        await reload_lock.acquire()
        try:
            try:
                raw, path_map = await _bundle_body(request)
                bundle.import_bundle(raw, state, catalog, path_map)
            except GatewayError as exc:
                return error_response(exc)
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.get("/admin/policy/{model_id}")
    async def policy_model(model_id: str):
        loaded = state.current()
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(model_id))
        eff = loaded.effective(spec, utcnow(), state.restarted_at)
        return JSONResponse(
            {
                "model": model_id,
                "tools": sorted(eff.tools),
                "skills": sorted(eff.skills),
                "temporary": eff.temporary,
            }
        )

    @app.post("/admin/smoke")
    async def smoke(request: Request):
        body = await json_body(request)
        model_id = body.get("model", "")
        loaded = state.current()
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(model_id))
        headers = {"Accept": "text/event-stream"}

        async def smoke_audit(decision: str, code: str | None) -> None:
            await audit_write(
                {
                    "model": model_id,
                    "decision": decision,
                    "denial_reasons": [code] if code else [],
                    "test_auth": False,
                    "smoke": True,
                }
            )

        key_path = spec.upstream_key_file
        if key_path:
            try:
                headers["Authorization"] = read_bearer(key_path)
            except GatewayError as exc:
                await smoke_audit("denied", exc.code)
                return JSONResponse({"model": model_id, "status": "fail", "error": exc.code})
        payload = {
            "model": spec.id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "stream": True,
        }
        started = time.monotonic()
        smoke_timeout = httpx.Timeout(connect=2.0, read=30.0, write=30.0, pool=5.0)

        try:
            async with httpx.AsyncClient(timeout=smoke_timeout) as client:
                async with client.stream(
                    "POST",
                    f"{spec.upstream.rstrip('/')}/chat/completions",
                    json=payload,
                    headers=headers,
                ) as resp:
                    if resp.status_code != 200:
                        state.last_health_ok[spec.id] = ""
                        state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
                        state.last_probe_error[spec.id] = smoke_error(resp.status_code)
                        await smoke_audit("denied", smoke_error(resp.status_code))
                        return JSONResponse(
                            {
                                "model": model_id,
                                "status": "fail",
                                "error": smoke_error(resp.status_code),
                                "finish_reason": None,
                            }
                        )
                    finish = None
                    async for line in resp.aiter_lines():
                        if line.startswith("data:"):
                            try:
                                p = json.loads(line[5:].strip())
                                fr = (p.get("choices") or [{}])[0].get("finish_reason")
                                if fr:
                                    finish = fr
                            except (json.JSONDecodeError, IndexError):
                                pass
                    state.last_health_ok[spec.id] = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                    state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
                    await smoke_audit("allow", None)
                    state.last_probe_error[spec.id] = None
                    return JSONResponse(
                        {
                            "model": model_id,
                            "status": "pass",
                            "latency_ms": int((time.monotonic() - started) * 1000),
                            "finish_reason": finish,
                        }
                    )
        except httpx.HTTPError:
            state.last_health_ok[spec.id] = ""
            state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
            await smoke_audit("denied", "upstream_unavailable")
            state.last_probe_error[spec.id] = "upstream_unavailable"
            return JSONResponse({"model": model_id, "status": "fail", "error": "upstream_unavailable"})

    @app.get("/admin/keys")
    async def keys():
        loaded = state.current()
        out = []
        for mid, spec in sorted(loaded.models.items()):
            if state.primary_of_mid(mid) != mid:
                continue
            exists = bool(spec.key_file) and Path(spec.key_file).exists()
            mtime = None
            if exists:
                mtime = datetime.fromtimestamp(Path(spec.key_file).stat().st_mtime, tz=utcnow().tzinfo).strftime("%Y-%m-%dT%H:%M:%SZ")
            out.append(
                {
                    "model": mid,
                    "mode": spec.auth_mode,
                    "key_file": spec.key_file,
                    "exists": exists,
                    "last_modified": mtime,
                    "shared_key_group": spec.shared_key_group,
                }
            )
        return JSONResponse({"keys": out})

    @app.post("/admin/keys/rotate")
    async def rotate(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            model_id = body.get("model", "")
            new_file = body.get("new_key_file")
            loaded = state.current()
            spec = loaded.resolve(model_id)
            if spec is None or spec.auth_mode != "issued-loopback":
                return error_response(rotation_failed())
            tmp = None
            try:
                src = Path(new_file)
                data = src.read_text(encoding="utf-8")
                lines = data.splitlines()
                if len(lines) != 1 or not lines[0].strip():
                    return error_response(rotation_failed())
                try:
                    normalize_bearer_line(lines[0])
                except GatewayError:
                    return error_response(rotation_failed())
                target = Path(spec.key_file)
                tmp = target.with_name(target.name + ".new.tmp")
                with open(tmp, "w", encoding="utf-8") as fh:
                    os.chmod(tmp, 0o600)
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, target)
            except (OSError, ValueError, TypeError):
                return error_response(rotation_failed())
            finally:
                if tmp is not None and tmp.exists():
                    tmp.unlink()
            state.load()
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/restart")
    async def restart():
        server = getattr(app.state, "server", None)
        if server is None:
            return error_response(
                GatewayError(503, "restart_unavailable", "This process has no server handle.")
            )
        app.state.exit_code = 75
        app.state.shutting_down = True

        async def _stop() -> None:
            await asyncio.sleep(0.1)
            current = getattr(app.state, "server", None)
            if current is not None and hasattr(current, "should_exit"):
                current.should_exit = True

        asyncio.create_task(_stop())
        return JSONResponse({"status": "accepted"}, status_code=202)

    @app.post("/admin/allowlist/copy")
    async def allowlist_copy(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            from_id = body.get("from")
            to_id = body.get("to")
            if not from_id or not to_id:
                from .errors import invalid_manifest

                return error_response(invalid_manifest("from and to are required"))
            src = loaded.resolve(from_id)
            dst = loaded.resolve(to_id)
            if src is None or dst is None:
                from .errors import unknown_model

                return error_response(unknown_model(from_id or to_id))
            kind = writer.require_allowlist_type(body.get("type", "tool"))
            if "names" in body:
                copied = [n.strip() for n in (body.get("names") or []) if isinstance(n, str) and n.strip()]
            else:
                copied = list(src.tool_allowlist if kind == "tool" else src.skill_allowlist)
            updated = replace(dst, tool_allowlist=copied) if kind == "tool" else replace(dst, skill_allowlist=copied)
            writer.replace_manifest(
                writer.model_path(state.dir, state.primary_of_mid(dst.id)),
                writer.model_to_yaml(updated),
                state,
            )
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.get("/admin/logs/tail")
    async def logs(lines: int = 100):
        lines = min(max(lines, 1), 1000)
        path = state.log_path()
        try:
            content = _tail_lines(path, lines)
        except FileNotFoundError:
            return PlainTextResponse(f"log file not found: {path}\n", media_type="text/plain")
        except OSError as exc:
            return JSONResponse(
                {
                    "error": {
                        "code": "manifest_unavailable",
                        "message": f"cannot read log: {exc}",
                    }
                },
                status_code=503,
            )
        return PlainTextResponse(content, media_type="text/plain")

    @app.post("/admin/test-connection")
    async def test_connection(request: Request):
        body = await json_body(request)
        model_id = body.get("model", "")
        probe = body.get("probe", "health")
        bearer = body.get("bearer") or ""
        loaded = state.current()
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(model_id))
        url = probe_url(spec.upstream or "", probe)
        started = time.monotonic()
        headers = {}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        elif spec.upstream_key_file:
            try:
                headers["Authorization"] = read_bearer(spec.upstream_key_file)
            except GatewayError:
                headers = {}
        try:
            async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT_SECONDS) as client:
                resp = await client.get(url, headers=headers)
                if probe == "health" and resp.status_code == 200:
                    state.last_health_ok[spec.id] = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                    state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
                    state.last_probe_error[spec.id] = None
                elif probe == "health":
                    state.last_health_ok[spec.id] = ""
                    state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
                    state.last_probe_error[spec.id] = f"status {resp.status_code}"
                result: dict = {
                    "status": resp.status_code,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                }
                if probe == "models" and resp.status_code == 200:
                    try:
                        body = resp.json()
                        rows = body.get("data") or body.get("models") or []
                        result["ids"] = [row.get("id") for row in rows if isinstance(row, dict) and row.get("id")]
                    except (ValueError, KeyError):
                        result["ids"] = []
                return JSONResponse(result)
        except httpx.HTTPError as exc:
            state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
            state.last_probe_error[spec.id] = "upstream_unavailable"
            return JSONResponse({"status": 503, "error": "upstream_unavailable", "message": str(exc)})

    @app.post("/admin/test-auth")
    async def test_auth(request: Request):
        """Check the local comparison key. Never opens a socket to upstream.

        The probe bearer comes from the ``bearer`` body field; the
        ``Authorization`` header is the admin bearer (item 55).
        """
        body = await json_body(request)
        bearer = body.get("bearer") or ""
        model_id = body.get("model", "")
        loaded = state.current()
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(model_id))
        if not bearer:
            return JSONResponse({"status": 400, "forwarded": False, "reason": "missing_bearer"})
        authorization = f"Bearer {bearer}"
        if spec.auth_mode == "forwarded":
            return JSONResponse({"status": 502, "forwarded": False, "reason": "forwarded_mode_has_no_local_key"})
        try:
            expected = read_bearer(spec.key_file)
        except GatewayError:
            state.test_auth_blocked += 1
            await audit_write(
                {
                    "model": spec.id,
                    "decision": "denied",
                    "denial_reasons": ["auth_failed"],
                    "auth_mode": spec.auth_mode,
                    "prompt_filter_mode": "passthrough",
                    "test_auth": True,
                }
            )
            return JSONResponse({"status": 502, "forwarded": False})
        if not hmac.compare_digest(authorization.encode(), expected.encode()):
            state.test_auth_blocked += 1
            await audit_write(
                {
                    "model": spec.id,
                    "decision": "denied",
                    "denial_reasons": ["auth_failed"],
                    "auth_mode": spec.auth_mode,
                    "prompt_filter_mode": "passthrough",
                    "test_auth": True,
                }
            )
            return JSONResponse({"status": 502, "forwarded": False})
        return JSONResponse({"status": 200, "forwarded": False, "reason": "local_key_match"})

    # model CRUD (§2.18–§2.23)

    @app.get("/admin/models")
    async def admin_models():
        loaded = state.current()
        out = [loaded.resolve(mid).as_object() for mid in sorted(loaded.models) if state.primary_of_mid(mid) == mid]
        return JSONResponse({"models": out})

    @app.get("/admin/models/{model_id}")
    async def admin_model(model_id: str):
        loaded = state.current()
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(model_id))
        return JSONResponse(spec.as_object())

    # --- Deployment-config surface (Model Server Deployment Config API) ------

    @app.get("/admin/models/{model_id}/deployment")
    async def admin_model_deployment(model_id: str):
        from .deployment import fetch_deployment

        try:
            payload = await fetch_deployment(state, model_id)
        except GatewayError as exc:
            return error_response(exc)
        return JSONResponse(payload)

    @app.get("/admin/models/{model_id}/deployment/flags")
    async def admin_model_deployment_flags(model_id: str):
        from .deployment import fetch_deployment

        try:
            payload = await fetch_deployment(state, model_id)
        except GatewayError as exc:
            return error_response(exc)
        deployment = payload.get("deployment") or {}
        flags = deployment.get("flags") if isinstance(deployment, dict) else None
        return JSONResponse(
            {
                "model_id": payload.get("model_id"),
                "aliases": payload.get("aliases") or [],
                "upstream_reachable": payload.get("upstream_reachable"),
                "policy_version": payload.get("policy_version"),
                "flags": flags,
            }
        )

    @app.get("/admin/deployments")
    async def admin_deployments():
        from .deployment import fetch_deployments

        loaded = state.current()
        primaries = [mid for mid in sorted(loaded.models) if state.primary_of_mid(mid) == mid]
        payloads = await fetch_deployments(state, primaries)
        return JSONResponse({"deployments": payloads, "policy_version": state.policy_version})

    @app.post("/admin/models")
    async def create_model(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            try:
                spec = writer.spec_from_body(body)
            except GatewayError as exc:
                return error_response(exc)
            if not spec.upstream:
                return error_response(invalid_manifest("spec.upstream is required", spec.id))
            if spec.id in state.current().models:
                return error_response(invalid_manifest(f"model id already registered: {spec.id}", spec.id))
            try:
                commit_model(state, spec)
            except GatewayError as exc:
                return error_response(exc)
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.put("/admin/models/{model_id}")
    async def update_model(model_id: str, request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            try:
                spec = writer.spec_from_body(body)
            except GatewayError as exc:
                return error_response(exc)
            if spec.id != model_id:
                return error_response(invalid_manifest("metadata.id must match the path", model_id))
            try:
                path = writer.model_path(state.dir, model_id)
            except GatewayError as exc:
                return error_response(exc)
            try:
                commit_model(state, spec, path)
            except GatewayError as exc:
                return error_response(exc)
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.delete("/admin/models/{model_id}")
    async def delete_model(model_id: str):
        loaded = state.current()
        spec = loaded.resolve(model_id)
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(model_id))
        primary = state.primary_of_mid(spec.id)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            try:
                path = writer.model_path(state.dir, primary)
                writer.remove_manifest(state, path)
            except (OSError, GatewayError) as exc:
                return error_response(invalid_manifest(f"cannot remove manifest: {exc}", model_id))
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/models/{model_id}/maintenance")
    async def maintenance(model_id: str, request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            spec = loaded.resolve(model_id)
            if spec is None:
                from .errors import unknown_model

                return error_response(unknown_model(model_id))
            primary = state.primary_of_mid(spec.id)
            updated = replace(loaded, maintenance={**loaded.maintenance, primary: writer.parse_bool(body.get("enabled", True), "enabled", primary)})
            writer.atomic_write(
                state.dir / "runtime-overrides.yaml",
                writer.overrides_to_yaml(updated, utcnow()),
            )
            state.load()
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/temporary-rules")
    async def add_rule(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            spec = loaded.resolve(body.get("model", ""))
            if spec is None:
                from .errors import unknown_model

                return error_response(unknown_model(body.get("model", "")))
            primary = state.primary_of_mid(spec.id)
            try:
                rule = writer.validate_temporary_rule(body, primary)
            except GatewayError as exc:
                return error_response(exc)
            updated = replace(loaded, temporary_rules=[*loaded.temporary_rules, rule])
            writer.atomic_write(
                state.dir / "runtime-overrides.yaml",
                writer.overrides_to_yaml(updated, utcnow()),
            )
            state.load()
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.delete("/admin/temporary-rules")
    async def remove_rule(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            spec = loaded.resolve(body.get("model", ""))
            if spec is None:
                from .errors import unknown_model

                return error_response(unknown_model(body.get("model", "")))
            primary = state.primary_of_mid(spec.id)
            kept = [r for r in loaded.temporary_rules if not (r.model == primary and r.type == body.get("type") and r.name == body.get("name"))]
            updated = replace(loaded, temporary_rules=kept)
            writer.atomic_write(
                state.dir / "runtime-overrides.yaml",
                writer.overrides_to_yaml(updated, utcnow()),
            )
            state.load()
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/inbox/ignore")
    async def inbox_ignore_add(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            model = body.get("model", "")
            name = body.get("name", "")
            if not model or not name:
                return error_response(invalid_manifest("model and name are required"))
            entry = {"model": model, "name": name}
            if entry in loaded.ignored_denials:
                return JSONResponse(reload_response())
            updated = replace(loaded, ignored_denials=[*loaded.ignored_denials, entry])
            writer.atomic_write(
                state.dir / "runtime-overrides.yaml",
                writer.overrides_to_yaml(updated, utcnow()),
            )
            state.load()
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.delete("/admin/inbox/ignore")
    async def inbox_ignore_remove(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            model = body.get("model", "")
            name = body.get("name", "")
            entry = {"model": model, "name": name}
            kept = [e for e in loaded.ignored_denials if e != entry]
            updated = replace(loaded, ignored_denials=kept)
            writer.atomic_write(
                state.dir / "runtime-overrides.yaml",
                writer.overrides_to_yaml(updated, utcnow()),
            )
            state.load()
            return JSONResponse(reload_response())
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/allowlist/add")
    async def allowlist_add(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            spec = loaded.resolve(body.get("model", ""))
            if spec is None:
                from .errors import unknown_model

                return error_response(unknown_model(body.get("model", "")))
            primary = state.primary_of_mid(spec.id)
            kind = writer.require_allowlist_type(body.get("type", "tool"))
            lst = list(spec.tool_allowlist if kind == "tool" else spec.skill_allowlist)
            if body.get("name") and body["name"] not in lst:
                lst.append(body["name"])
            updated = replace(spec, tool_allowlist=lst) if kind == "tool" else replace(spec, skill_allowlist=lst)
            writer.replace_manifest(
                writer.model_path(state.dir, primary),
                writer.model_to_yaml(updated),
                state,
            )
            fresh = state.current().resolve(body["model"])
            eff = state.current().effective(fresh, utcnow(), state.restarted_at)
            return JSONResponse(
                {
                    "model": body["model"],
                    "tools": sorted(eff.tools),
                    "skills": sorted(eff.skills),
                    "policy_version": state.policy_version,
                }
            )
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/allowlist/remove")
    async def allowlist_remove(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            spec = loaded.resolve(body.get("model", ""))
            if spec is None:
                from .errors import unknown_model

                return error_response(unknown_model(body.get("model", "")))
            primary = state.primary_of_mid(spec.id)
            kind = writer.require_allowlist_type(body.get("type", "tool"))
            lst = list(spec.tool_allowlist if kind == "tool" else spec.skill_allowlist)
            if body.get("name") in lst:
                lst.remove(body["name"])
            updated = replace(spec, tool_allowlist=lst) if kind == "tool" else replace(spec, skill_allowlist=lst)
            writer.replace_manifest(
                writer.model_path(state.dir, primary),
                writer.model_to_yaml(updated),
                state,
            )
            fresh = state.current().resolve(body["model"])
            eff = state.current().effective(fresh, utcnow(), state.restarted_at)
            return JSONResponse(
                {
                    "model": body["model"],
                    "tools": sorted(eff.tools),
                    "skills": sorted(eff.skills),
                    "policy_version": state.policy_version,
                }
            )
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/allowlist/apply")
    async def allowlist_apply(request: Request):
        body = await json_body(request)
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            model_id = body.get("model", "")
            spec = loaded.resolve(model_id)
            if spec is None:
                from .errors import unknown_model

                return error_response(unknown_model(model_id))
            primary = state.primary_of_mid(spec.id)
            kind = writer.require_allowlist_type(body.get("type", "tool"))
            lst = list(spec.tool_allowlist if kind == "tool" else spec.skill_allowlist)
            added: list[str] = []
            already: list[str] = []
            removed: list[str] = []
            missing: list[str] = []

            def _clean(key: str) -> list[str]:
                raw = body.get(key) or []
                if isinstance(raw, str):
                    raw = [raw]
                return [n.strip() for n in raw if isinstance(n, str) and n.strip()]

            for name in _clean("add"):
                if name in lst:
                    already.append(name)
                else:
                    lst.append(name)
                    added.append(name)
            for name in _clean("remove"):
                if name in lst:
                    lst.remove(name)
                    removed.append(name)
                else:
                    missing.append(name)
            if added or removed:
                updated = replace(spec, tool_allowlist=lst) if kind == "tool" else replace(spec, skill_allowlist=lst)
                writer.replace_manifest(
                    writer.model_path(state.dir, primary),
                    writer.model_to_yaml(updated),
                    state,
                )
            fresh = state.current().resolve(model_id)
            eff = state.current().effective(fresh, utcnow(), state.restarted_at)
            return JSONResponse(
                {
                    "model": model_id,
                    "type": kind,
                    "added": added,
                    "already": already,
                    "removed": removed,
                    "missing": missing,
                    "tools": sorted(eff.tools),
                    "skills": sorted(eff.skills),
                    "policy_version": state.policy_version,
                }
            )
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.get("/admin/hard-deny")
    async def hard_deny():
        loaded = state.current()
        return JSONResponse(_hard_deny_body(loaded, state.policy_version))

    def _hard_copies(loaded) -> dict[str, list[str]]:
        return {
            "tool": list(loaded.hard_deny_names),
            "prefix": list(loaded.hard_deny_prefixes),
        }

    def _write_hard_copies(copies: dict[str, list[str]]) -> None:
        text = writer.hard_deny_to_yaml(copies["tool"], copies["prefix"])
        writer.replace_manifest(state.dir / "hard-deny.yaml", text, state)

    @app.post("/admin/hard-deny/add")
    async def hard_deny_add(request: Request):
        body = await json_body(request)
        kind = body.get("type", "")
        name = body.get("name") or ""
        if kind == "skill":
            return error_response(invalid_manifest("skill identifiers are not subject to hard-deny"))
        if kind not in {"tool", "prefix"} or not str(name).strip():
            return error_response(invalid_manifest("hard-deny type or name is invalid"))
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            copies = _hard_copies(loaded)
            if name in copies[kind]:
                return JSONResponse({"added": False, "policy_version": state.policy_version})
            copies[kind].append(name)
            _write_hard_copies(copies)
            return JSONResponse({"added": True, "policy_version": state.policy_version})
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/hard-deny/remove")
    async def hard_deny_remove(request: Request):
        body = await json_body(request)
        kind = body.get("type", "")
        name = body.get("name") or ""
        if kind == "skill":
            return error_response(invalid_manifest("skill identifiers are not subject to hard-deny"))
        if kind not in {"tool", "prefix"} or not str(name).strip():
            return error_response(invalid_manifest("hard-deny type or name is invalid"))
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            copies = _hard_copies(loaded)
            if name not in copies[kind]:
                return JSONResponse({"removed": False, "policy_version": state.policy_version})
            copies[kind].remove(name)
            _write_hard_copies(copies)
            return JSONResponse({"removed": True, "policy_version": state.policy_version})
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/hard-deny/apply")
    async def hard_deny_apply(request: Request):
        body = await json_body(request)
        kind = body.get("type", "")
        if kind == "skill":
            return error_response(invalid_manifest("skill identifiers are not subject to hard-deny"))
        if kind not in {"tool", "prefix"}:
            return error_response(invalid_manifest("hard-deny type or name is invalid"))
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            copies = _hard_copies(loaded)
            lst = copies[kind]
            added: list[str] = []
            already: list[str] = []
            removed: list[str] = []
            missing: list[str] = []

            def _clean(key: str) -> list[str]:
                raw = body.get(key) or []
                if isinstance(raw, str):
                    raw = [raw]
                return [n.strip() for n in raw if isinstance(n, str) and n.strip()]

            for name in _clean("add"):
                if name in lst:
                    already.append(name)
                else:
                    lst.append(name)
                    added.append(name)
            for name in _clean("remove"):
                if name in lst:
                    lst.remove(name)
                    removed.append(name)
                else:
                    missing.append(name)
            if added or removed:
                _write_hard_copies(copies)
            return JSONResponse(
                {
                    "type": kind,
                    "added": added,
                    "already": already,
                    "removed": removed,
                    "missing": missing,
                    "names": copies["tool"],
                    "prefixes": copies["prefix"],
                    "policy_version": state.policy_version,
                }
            )
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.get("/admin/audit/{request_id}/capture")
    async def audit_capture(request_id: str):
        return JSONResponse({"records": capture.read(request_id)})

    @app.get("/admin/audit/{request_id}/request")
    async def audit_request(request_id: str):
        payload = await asyncio.to_thread(capture.read_request, request_id)
        messages = payload.get("messages") if isinstance(payload, dict) else None
        return JSONResponse({"messages": messages})

    @app.get("/admin/connection-status")
    async def connection_status():
        loaded = state.current()
        models = {}
        for mid, spec in sorted(loaded.models.items()):
            if state.primary_of_mid(mid) != mid:
                continue
            probed = mid in state.last_health_ok
            last_ok = state.last_health_ok.get(mid)
            models[mid] = {
                "upstream": spec.upstream,
                "upstream_status": "ok" if probed and last_ok else ("fail" if probed else None),
                "latency_ms": state.last_probe_latency.get(mid),
                "last_probe": last_ok,
                "error": state.last_probe_error.get(mid),
            }
        return JSONResponse(
            {
                "gateway_status": "ok" if state.gateway_state == "ready" else "fail",
                "models": models,
            }
        )

    @app.get("/admin/settings")
    async def admin_settings():
        loaded = state.current()
        return JSONResponse(
            {
                "known_tool_registry": loaded.known_tool_registry,
                "preamble_locator_pattern": loaded.preamble_locator_pattern,
                "catalog_stale_after_seconds": loaded.catalog_stale_after_seconds,
                "catalog_retention_days": loaded.catalog_retention_days,
                **loaded.gateway_extra,
            }
        )

    @app.post("/admin/settings")
    async def admin_settings_write(request: Request):
        body = await json_body(request)
        allowed = {"known_tool_registry", "preamble_locator_pattern", "catalog_stale_after_seconds", "catalog_retention_days", "extra"}
        unknown = set(body) - allowed
        if unknown:
            return error_response(invalid_manifest(f"unknown settings: {', '.join(sorted(unknown))}"))
        guard_error = policy_guard()
        if guard_error is not None:
            return guard_error
        await reload_lock.acquire()
        try:
            loaded = state.current()
            registry = body.get("known_tool_registry", loaded.known_tool_registry)
            if not isinstance(registry, list) or not all(isinstance(item, str) for item in registry):
                return error_response(invalid_manifest("known_tool_registry must be a list of strings"))
            pattern = body.get("preamble_locator_pattern", loaded.preamble_locator_pattern)
            if not isinstance(pattern, str):
                return error_response(invalid_manifest("preamble_locator_pattern must be a string"))
            import re

            try:
                re.compile(pattern)
            except re.error as exc:
                return error_response(invalid_manifest(f"preamble_locator_pattern is not a regex: {exc}"))
            stale = writer.parse_limit(body.get("catalog_stale_after_seconds", loaded.catalog_stale_after_seconds), "catalog_stale_after_seconds", None)
            retention = writer.parse_limit(body.get("catalog_retention_days", loaded.catalog_retention_days), "catalog_retention_days", None)
            if stale is None or retention is None:
                return error_response(invalid_manifest("catalog settings must be positive integers"))
            extra = body.get("extra") if "extra" in body else None
            if extra is not None and not isinstance(extra, dict):
                return error_response(invalid_manifest("extra must be an object"))
            text = writer.gateway_to_yaml(registry, pattern, stale, retention, extra)
            writer.replace_manifest(state.dir / "gateway.yaml", text, state)
            saved = state.current().gateway_extra.get("cost_comparisons") or []
            rollup.price_missing(list(saved) if isinstance(saved, list) else [])
            return JSONResponse({"status": "reloaded", "policy_version": state.policy_version})
        finally:
            reload_lock.release()
            reload_guard.release()

    @app.post("/admin/smoke/remediation")
    async def smoke_remediation():
        fixture = Path(__file__).with_name("fixtures") / "remediation_smoke.xml"
        if not fixture.is_file():
            return error_response(GatewayError(500, "smoke_fixture_missing", "remediation smoke fixture is missing"))
        text = fixture.read_text(encoding="utf-8")
        messages = [{"role": "system", "content": text}]
        planned = plan_remediation(messages, None, [], None)
        result = apply_remediation(planned, ["kept-skill"], ["read_file"], lambda _n, _r: False, None, None, [])
        forwarded = json.dumps(result.messages)
        ok = "dropped-skill" not in forwarded and "kept-skill" in forwarded and result.bytes_removed.get("skills", 0) > 0
        return JSONResponse(
            {
                "status": "pass" if ok else "fail",
                "payload_stripped": result.stripped,
                "payload_warnings": result.warnings,
                "bytes_removed": result.bytes_removed,
                "forwarded_has_dropped_skill": "dropped-skill" in forwarded,
            }
        )

    @app.post("/admin/dry-run")
    async def dry_run(request: Request):
        body = await json_body(request)
        loaded = state.current()
        spec = loaded.resolve(body.get("model", ""))
        if spec is None:
            from .errors import unknown_model

            return error_response(unknown_model(body.get("model", "")))
        messages = body.get("messages") or []
        tools = body.get("tools")
        before = json.dumps({"messages": messages, "tools": tools}, sort_keys=True)
        planned = plan_remediation(messages, tools, loaded.known_tool_registry, loaded.preamble_locator_pattern)
        eff = loaded.effective(spec, utcnow(), state.restarted_at)
        result = apply_remediation(
            planned,
            list(eff.skills),
            list(eff.tools),
            lambda _n, raw, loaded=loaded, spec=spec: loaded.tool_is_denied(spec, raw, catalog.registry),
            None,
            loaded.preamble_locator_pattern,
            loaded.known_tool_registry,
        )
        after = json.dumps({"messages": result.messages, "tools": result.tools}, sort_keys=True)
        return JSONResponse(
            {
                "payload_stripped": result.stripped,
                "payload_warnings": result.warnings,
                "bytes_removed": result.bytes_removed,
                "bytes_before": len(before.encode()),
                "bytes_after": len(after.encode()),
            }
        )

    @app.get("/admin/metrics")
    async def metrics():
        return JSONResponse(state.snapshot_metrics())

    @app.get("/admin/catalog")
    async def admin_catalog():
        # The name must not be `catalog`. That assignment shadows the Catalog
        # instance in this function and the handler then calls itself.
        status = catalog.status()
        if status == "missing":
            return JSONResponse({"tools": [], "skills": [], "status": "missing"})
        if status == "disabled":
            return error_response(GatewayError(500, "catalog_unavailable", "Catalog could not be read"))
        try:
            tools, skills = await asyncio.to_thread(catalog.read_catalog, state.current().catalog_stale_after_seconds)
        except sqlite3.Error as exc:
            return error_response(GatewayError(500, "catalog_unavailable", f"Catalog could not be read: {exc}"))
        return JSONResponse({"tools": tools, "skills": skills, "status": "ok"})

    return app


def _hard_deny_body(loaded, policy_version: int) -> dict:
    return {
        "prefixes": loaded.hard_deny_prefixes,
        "names": loaded.hard_deny_names,
        "policy_version": policy_version,
    }


def _call_name(call: dict) -> str | None:
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = function.get("name") or call.get("name") or ""
    if not isinstance(name, str) or not name.strip():
        return None
    return name


def _sanitize_nonsse(parsed: dict, loaded, spec, registry, restarted_at) -> tuple[dict, str, list[str]]:
    """Drop denied tool calls in a non-SSE body. Always returns the body.

    An unnameable or malformed call sets ``decision: denied`` and
    ``malformed_arguments:``; the body is still returned with a refusal so the
    caller can respond 200 instead of 502.
    """
    from .identity import name_allowed
    from .sanitizer import REFUSAL

    reasons: list[str] = []
    denied = False
    kept_any = False
    effective = loaded.effective(spec, utcnow(), restarted_at)

    def _filter(calls: list) -> list:
        nonlocal denied, kept_any
        kept = []
        for call in calls:
            if not isinstance(call, dict):
                denied = True
                reasons.append("malformed_arguments:")
                continue
            name = _call_name(call)
            if name is None:
                denied = True
                reasons.append("malformed_arguments:")
                continue
            if name_allowed(name, effective.tools, registry) and not loaded.tool_is_denied(spec, name, registry):
                kept.append(call)
                kept_any = True
            else:
                denied = True
                reasons.append(f"tool_not_allowed:{name}")
        return kept

    choices = parsed.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if not isinstance(message, dict) or "tool_calls" not in message:
                continue
            kept = _filter(message.get("tool_calls") or [])
            if kept:
                message["tool_calls"] = kept
            else:
                message.pop("tool_calls", None)
                message["content"] = REFUSAL
    if isinstance(parsed.get("tool_calls"), list):
        kept = _filter(parsed["tool_calls"])
        if kept:
            parsed["tool_calls"] = kept
        else:
            parsed.pop("tool_calls", None)
            parsed["content"] = REFUSAL
    decision = "denied" if denied and not kept_any else "allow"
    return parsed, decision, reasons


def probe_url(upstream: str, probe: str) -> str:
    base = upstream.rstrip("/")
    if probe == "models":
        return base + "/models"
    if base.endswith("/v1"):
        return base[: -len("/v1")] + "/health"
    return base + "/health"


async def probe_health_once(state) -> None:
    """Probe every primary upstream once and record health state.

    One model failure does not cancel the others. A 3-second timeout keeps
    a single slow upstream from stalling the whole loop.
    """
    loaded = state.current()
    for mid, spec in sorted(loaded.models.items()):
        if state.primary_of_mid(mid) != mid:
            continue
        if not spec.upstream:
            continue
        url = probe_url(spec.upstream, "health")
        started = time.monotonic()
        headers = {}
        if spec.upstream_key_file:
            try:
                headers["Authorization"] = read_bearer(spec.upstream_key_file)
            except GatewayError:
                headers = {}
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                state.last_health_ok[spec.id] = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
                state.last_probe_error[spec.id] = None
            else:
                state.last_health_ok[spec.id] = ""
                state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
                state.last_probe_error[spec.id] = f"status {resp.status_code}"
        except httpx.HTTPError:
            state.last_health_ok[spec.id] = ""
            state.last_probe_latency[spec.id] = int((time.monotonic() - started) * 1000)
            state.last_probe_error[spec.id] = "upstream_unavailable"


async def _health_probe_loop(state) -> None:
    """Run probe_health_once every 20 seconds while the gateway runs."""
    while True:
        await asyncio.sleep(20)
        try:
            await probe_health_once(state)
        except Exception:
            logging.getLogger("fleet_gateway").exception("health probe loop failed")


def commit_model(state, spec, path: Path | None = None) -> None:
    path = path or (state.dir / "models" / f"{spec.id}.yaml")
    writer.replace_manifest(path, writer.model_to_yaml(spec), state)

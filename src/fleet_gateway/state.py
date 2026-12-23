"""Runtime state: policy snapshot, process state, in-flight counts, metrics (schemas §1.2, §2.1, §2.2)."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from .errors import GatewayError, invalid_manifest
from .manifests import LoadedManifests, ManifestLoader
from .metrics import MetricsLog
from .paths import state_dir


def utcnow() -> datetime:
    return datetime.now(UTC)


def _deployment_probe_ttl_seconds() -> float:
    raw = os.environ.get("DEPLOYMENT_PROBE_TTL_SECONDS", "20")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 20.0


class RuntimeState:
    def __init__(self, manifests_dir: Path, metrics_path: Path | None = None) -> None:
        self.dir = Path(manifests_dir)
        self.loader = ManifestLoader(self.dir, self)
        self.lock = threading.Lock()
        self.policy: LoadedManifests | None = None
        self.policy_version = 0
        self.restarted_at = utcnow()
        self.started_at = time.monotonic()
        self.gateway_state = "starting"
        self.in_flight: dict[str, int] = {}
        self.events: list[tuple[float, str, str, str | None]] = []
        self.metrics_path = metrics_path or (state_dir() / "metrics.jsonl")
        self.metrics = MetricsLog(self.metrics_path)
        self._last_rewrite: float = 0.0
        self.test_auth_blocked = 0
        self.memory_last_error: str | None = None
        self.last_health_ok: dict[str, str] = {}
        self.last_probe_latency: dict[str, int | None] = {}
        self.last_probe_error: dict[str, str | None] = {}
        self.token_counts: dict[str, dict[str, int]] = {}
        self.audit = None
        self.last_load_ok: str | None = None
        self.last_load_error: str | None = None
        self.expired_seen: set[tuple[str, str, str, str]] = set()
        # TTL cache of merged deployment descriptors keyed by primary model id.
        # Invalidated on every successful manifest reload so policy edits are
        # reflected promptly. Protects single-slot llama.cpp upstreams from a
        # probe storm.
        self.deployment_cache: dict[str, tuple[float, dict]] = {}
        self.deployment_probe_ttl = _deployment_probe_ttl_seconds()
        self.remediation = {
            "gateway_parse_region_failed_total": 0,
            "gateway_strip_message_failed_total": 0,
            "gateway_strip_pass_failed_total": 0,
            "gateway_catalog_upsert_failed_total": 0,
            "gateway_allowlist_load_failed_total": 0,
            "gateway_bytes_removed_total": {"skills": 0, "tools": 0, "mcp": 0},
            "gateway_preamble_locator_miss_total": 0,
        }

    def load(self) -> LoadedManifests:
        try:
            loaded = self.loader.load()
        except GatewayError as exc:
            # §2.2: a failed reload leaves the previous policy intact.
            if self.policy is not None:
                self.gateway_state = "restart_required"
                self.last_load_error = exc.message
            else:
                self.gateway_state = "error"
                self.last_load_error = exc.message
            raise
        with self.lock:
            loaded = self._sweep_expired_locked(loaded)
            self.policy = loaded
            self.policy_version += 1
            self.gateway_state = "ready"
            self.last_load_ok = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            self.last_load_error = None
            self.deployment_cache.clear()
        return loaded

    def _sweep_expired_locked(self, loaded: LoadedManifests) -> LoadedManifests:
        """Drop timestamp rules that have expired. Caller holds state.lock."""
        now = utcnow()
        kept = []
        expired = []
        for rule in loaded.temporary_rules:
            if self._rule_expired(rule, now):
                expired.append(rule)
            else:
                kept.append(rule)
        if not expired:
            return loaded
        updated = replace(loaded, temporary_rules=kept)
        from .writer import atomic_write, overrides_to_yaml

        atomic_write(self.dir / "runtime-overrides.yaml", overrides_to_yaml(updated, now))
        audit = self.audit
        if audit is not None:
            for rule in expired:
                try:
                    audit.write(
                        {
                            "model": rule.model,
                            "decision": "allow",
                            "denial_reasons": ["temporary_rule_expired"],
                            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    )
                except OSError:
                    logging.getLogger("fleet_gateway").warning("audit write failed")
        return updated

    def _rule_expired(self, rule, now: datetime) -> bool:
        if rule.until == "restart":
            return False
        try:
            ts = datetime.fromisoformat(rule.until)
        except ValueError:
            return False
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return ts > self.restarted_at and ts <= now

    def deployment_cache_get(self, primary_id: str) -> dict | None:
        """Return a fresh cached deployment descriptor, or None if expired/absent."""
        with self.lock:
            entry = self.deployment_cache.get(primary_id)
            if entry is None:
                return None
            expires_at, payload = entry
            if time.time() < expires_at:
                return payload
            self.deployment_cache.pop(primary_id, None)
            return None

    def deployment_cache_set(self, primary_id: str, payload: dict, reachable: bool = True) -> None:
        """Cache a descriptor. A failed probe is retried after 2 seconds, not after the full TTL."""
        ttl = self.deployment_probe_ttl if reachable else min(self.deployment_probe_ttl, 2.0)
        with self.lock:
            self.deployment_cache[primary_id] = (time.time() + ttl, payload)

    def current(self) -> LoadedManifests:
        if self.policy is None:
            raise invalid_manifest("manifests are not loaded")
        return self.policy

    def primary_of_mid(self, model_id: str) -> str:
        return self.current().primary_of[model_id]

    def uptime_seconds(self) -> int:
        return int(time.monotonic() - self.started_at)

    def record(
        self,
        model: str,
        decision: str,
        upstream_error: bool = False,
        metric: str | None = None,
        *,
        prompt_text_tokens: int = 0,
        completion_text_tokens: int = 0,
        cached_prompt_tokens: int = 0,
        completion_billed_tokens: int = 0,
        usage_state: str | None = None,
    ) -> None:
        ts = time.time()
        with self.lock:
            self._note_tokens_locked(
                model,
                prompt_text_tokens,
                completion_text_tokens,
                usage_state,
                cached_prompt_tokens,
                completion_billed_tokens,
            )
            self.events.append((ts, model, decision, metric))
            self._prune_locked()
            rows = list(self.events)
            rewrite = ts - getattr(self, "_last_rewrite", 0) >= 3600
            with self.metrics.lock:
                try:
                    self.metrics.append_unlocked(ts, model, decision, metric)
                except OSError:
                    logging.getLogger("fleet_gateway").warning("metrics append failed")
                    return
                if not rewrite:
                    return
                try:
                    self.metrics.rewrite(rows)
                except OSError:
                    logging.getLogger("fleet_gateway").warning("metrics rewrite failed")
                    return
                self._last_rewrite = ts

    def _note_tokens_locked(
        self,
        model: str,
        prompt_text_tokens: int,
        completion_text_tokens: int,
        usage_state: str | None,
        cached_prompt_tokens: int = 0,
        completion_billed_tokens: int = 0,
    ) -> None:
        from .tokens import empty_token_bucket

        row = self.token_counts.setdefault(model, empty_token_bucket())
        row["requests"] += 1
        if usage_state == "present":
            row["requests_with_usage"] += 1
            row["prompt_text_tokens"] += max(0, int(prompt_text_tokens))
            row["cached_prompt_tokens"] += max(0, int(cached_prompt_tokens))
            row["completion_text_tokens"] += max(0, int(completion_text_tokens))
            row["completion_billed_tokens"] += max(0, int(completion_billed_tokens))
        elif usage_state == "missing":
            row["requests_missing_usage"] += 1

    def snapshot_tokens(self, model_ids: list[str]) -> dict[str, dict[str, int]]:
        from .tokens import empty_token_bucket

        with self.lock:
            rows = {mid: dict(self.token_counts.get(mid) or empty_token_bucket()) for mid in model_ids}
            fleet = empty_token_bucket()
            for mid in model_ids:
                for key in fleet:
                    fleet[key] += int(rows[mid].get(key) or 0)
                    rows[mid].setdefault(key, 0)
            return {"fleet": fleet, "models": rows}

    def load_durable_events(self) -> None:
        """Load rows from the last 24 hours of the metrics log into memory."""
        cutoff = time.time() - 86400
        rows = self.metrics.load_since(cutoff)
        with self.lock:
            self.events = rows
            self._prune_locked()

    def snapshot_metrics(self) -> dict[str, dict[str, int]]:
        with self.lock:
            self._prune_locked()
            now = time.time()
            out = {
                "1h": {"requests": 0, "denials": 0, "upstream_errors": 0, "request_errors": 0},
                "24h": {"requests": 0, "denials": 0, "upstream_errors": 0, "request_errors": 0},
            }
            models: dict[str, dict[str, int]] = {}
            for ts, model, _decision, metric in self.events:
                age = now - ts
                for window, limit in (("1h", 3600), ("24h", 86400)):
                    if age <= limit:
                        out[window]["requests"] += 1
                        if metric == "policy":
                            out[window]["denials"] += 1
                        if metric == "upstream":
                            out[window]["upstream_errors"] += 1
                        if metric == "request":
                            out[window]["request_errors"] += 1
                row = models.setdefault(model, {"requests": 0, "denials": 0, "upstream_errors": 0, "request_errors": 0})
                row["requests"] += 1
                if metric == "policy":
                    row["denials"] += 1
                if metric == "upstream":
                    row["upstream_errors"] += 1
                if metric == "request":
                    row["request_errors"] += 1
            return {**out, "models": models, "remediation": self.remediation}

    def _prune_locked(self) -> None:
        cutoff = time.time() - 86400
        self.events = [event for event in self.events if event[0] >= cutoff]

    def _maybe_rewrite(self) -> None:
        """Unused. record() rewrites under MetricsLog.lock, at most once per hour."""
        return

    def acquire_slot(self, model_id: str, limit: int | None) -> bool:
        with self.lock:
            current = self.in_flight.get(model_id, 0)
            if limit is not None and current >= limit:
                return False
            self.in_flight[model_id] = current + 1
            return True

    def release_slot(self, model_id: str) -> None:
        with self.lock:
            self.in_flight[model_id] = max(0, self.in_flight.get(model_id, 0) - 1)

    def drop_restart_rules(self) -> None:
        """Drop until:restart rules left on disk by a previous process."""
        loaded = self.current()
        kept = [rule for rule in loaded.temporary_rules if rule.until != "restart"]
        if len(kept) == len(loaded.temporary_rules):
            return
        loaded.temporary_rules = kept
        from . import writer

        writer.atomic_write(self.dir / "runtime-overrides.yaml", writer.overrides_to_yaml(loaded, utcnow()))
        self.load()

    def log_path(self) -> Path:
        raw = os.environ.get("FLEET_GATEWAY_LOG")
        if raw:
            return Path(raw)
        return state_dir() / "gateway.log"

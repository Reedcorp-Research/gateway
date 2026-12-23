# Skill: edit-state-metric

Scope: Issue 8 metric split only. One purpose: change `RuntimeState.record` signature and `snapshot_metrics` classification so `metric` is `policy`, `upstream`, or `request`.

## Files and exact locations

- `src/fleet_gateway/state.py`
  - Line ~35: `self.events: list[tuple[float, str, str, bool]]` → change bool to `str | None`
  - `def record(...)` → add `metric: str | None = None`, append `(time.time(), model, decision, metric)`
  - `snapshot_metrics()` → iterate `for ts, model, _decision, metric in self.events`; count `denials` only when `metric == "policy"`, `upstream_errors` only when `metric == "upstream"`, `request_errors` only when `metric == "request"`; add `request_errors` to `1h`, `24h` windows and per-model rows

## Call sites to update (in `src/fleet_gateway/app.py`)

- `state.record(model_id, "denied")` → `state.record(model_id, "denied", metric="request")` (unknown_model, model_disabled, model_busy, auth_failed, history_tool_denied, invalid_manifest)
- `state.record(spec.id, "denied", upstream_error=True)` → `state.record(spec.id, "denied", metric="upstream")` (no upstream, connect failure, non-200, non-JSON non-SSE)
- `state.record(spec.id, "denied", metric="policy")` (sanitizer denied, non-SSE malformed/denied tool call)
- `state.record(spec.id, decision)` in stream `gen()` → branch on `decision == "denied"` → `metric="policy"`, else `metric` absent/`allow`

## Do not touch

- Do not change audit decision word (`allow`/`denied`).
- Do not rename `denials_1h`.
- Keep `upstream_error` parameter for backward compatibility.

## Expected test

- `tests/test_followups.py::test_upstream_error_is_not_a_policy_denial` — updated to `metric="upstream"`
- `tests/test_followups.py::test_auth_failure_is_not_a_policy_denial` — new: `record("m1", "denied", metric="request")` → `denials == 0`, `request_errors == 1`, `upstream_errors == 0`
- `uv run pytest` and `uv run ruff check src tests` pass

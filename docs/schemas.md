# Fleet Gateway Schemas

**Status:** Implementation contracts. Subordinate to `docs/fleet-gateway-functional-specification.md`.  
**Purpose:** Exact shapes required to implement the gateway and management UI without further design decisions.

---

## 1. Manifest schema

The gateway loads two kinds of files:

- `manifests/models/<http-model-id>.yaml` — one file per model (or alias family).
- `manifests/runtime-overrides.yaml` — optional, written by the gateway when handling temporary-rule or maintenance endpoints. Loaded after the model files; overrides win.

### 1.1 Model manifest

```yaml
# manifests/models/qwen3.5-9b-exp.yaml
apiVersion: fleet.virtus/v1
kind: Model
metadata:
  id: qwen3.5-9b-exp # exact HTTP model field value
  owned_by: virtus-qwen35 # required; returned as owned_by in GET /v1/models
  aliases: # first-class list; each alias is registered as an additional model id sharing this spec
    - qwen3.5-9b-exp-low
  notes: "bounded one-file coder"
  shared_key_group: null # optional string; models with the same value share one key file
spec:
  upstream: "http://127.0.0.1:8097/v1"
  auth:
    mode: issued-loopback # forwarded | issued-loopback
    key_file: "/home/operator/.config/gateway/keys/model-a" # absolute path or null
  enabled: true # false = maintenance mode (overridden by runtime maintenance flag)
  max_in_flight: null # optional integer; null = unlimited. Enforced by 503 model_busy
  skill_denial_mode: soft # soft | hard. Default soft. hard adds skill_denied:<id> and sets decision denied
  tool_allowlist:
    - read_file
    - grep_search
  skill_allowlist:
    - code-review
    - refactor
  denied_prefixes: # optional extra prefixes beyond global hard-deny
    - experimental_
```

**Rules**

- `metadata.id` is the exact string that appears in the Chat Completions `model` field.
- `metadata.owned_by` is required. `GET /v1/models` returns this value as `owned_by`.
- `metadata.aliases` is a list of additional model ids that share this exact spec. The gateway registers each alias. Each alias appears as a separate entry in `GET /v1/models` with the same `owned_by`.
- `spec.auth.mode` is only `forwarded` or `issued-loopback`.
- When `mode` is `issued-loopback`, `auth.key_file` is the absolute path to the comparison file (mode 0600). The gateway rereads it on every request.
- When `mode` is `forwarded`, `auth.key_file` must be `null` or absent.
- `tool_allowlist` and `skill_allowlist` are lists of strings. Empty list means no tools / no marked skills.
- `enabled: false` causes the gateway to return `503 model_disabled` without contacting the upstream, unless a runtime maintenance flag overrides it.
- `max_in_flight` is an optional integer. When the number of in-flight requests for the model reaches this value the gateway returns `503 model_busy`. `null` means unlimited.
- `skill_denial_mode` is `soft` (default) or `hard`. `soft` populates `skills_removed` only and leaves `decision` unchanged. `hard` adds `skill_denied:<id>` to `denial_reasons` and sets `decision: denied`.
- If two files claim the same `id` or alias the gateway refuses to start and logs the conflict.

### 1.2 Runtime overrides

```yaml
# manifests/runtime-overrides.yaml
apiVersion: fleet.virtus/v1
kind: RuntimeOverrides
metadata:
  updated_at: "2026-11-21T07:00:00Z"
spec:
  temporary_rules:
    - model: qwen3.5-9b-exp
      type: tool # tool | skill
      name: run_in_terminal
      until: "restart" # "restart" | ISO-8601 timestamp
    - model: qwen4-35b-a3b-ud-q4_k_xl
      type: skill
      name: debug-assistant
      until: "2026-11-21T12:00:00Z"
  maintenance:
    - model: qwen3.6-35b-a3b
      enabled: false
```

**Rules**

- Temporary rules are additive to the permanent allowlists. A temporary skill rule adds the name to the effective skill allowlist until expiry.
- On reload the new effective set is used for subsequent requests only. A rule that expires mid-stream is not re-evaluated; the stream finishes under the policy active when the request began.
- `until: restart` expires when the gateway process restarts or when the UI explicitly clears it.
- A timestamp in the past is ignored.
- A runtime-overrides maintenance flag `enabled: false` overrides the model file’s `spec.enabled`. The UI “Disable” action must call `POST /admin/models/{id}/maintenance`.
- The gateway writes this file when it handles `POST /admin/temporary-rules`, `DELETE /admin/temporary-rules`, or `POST /admin/models/{id}/maintenance`, then reloads.

### 1.3 Global hard-deny (optional file)

```yaml
# manifests/hard-deny.yaml
apiVersion: fleet.virtus/v1
kind: HardDeny
spec:
  prefixes:
    - mcp_
  names:
    - delegate
    - runInTerminal
    - run_in_terminal
```

Hard-deny matching is case-sensitive. A name matches if it equals an entry in `names` or starts with an entry in `prefixes`. Matching is applied after the allowlist union (permanent + temporary). Hard-deny matching applies to tool names only. Skill identifiers are not subject to hard-deny; they are controlled solely by the skill allowlist and `skill_denial_mode`. The UI must warn if a tool allowlist contains a matching name. The current set is available via `GET /admin/hard-deny`.

### 1.4 Skill marker grammar

Canonical markers (system-role messages only):

- Start: `<!-- skill:NAME -->`
- End: `<!-- /skill -->`
- `NAME` matches `[a-zA-Z0-9_-]+`
- No nesting. No escaping.
- Markers outside system-role messages are ignored and left untouched.
- Malformed or unclosed markers are treated as unmarked text (passthrough).

**Example**

Before:

```text
<!-- skill:code-review -->
Review the diff carefully.
<!-- /skill -->
<!-- skill:unlisted -->
Secret skill text.
<!-- /skill -->
Other system text.
```

After (skill_allowlist contains only `code-review`):

```text
<!-- skill:code-review -->
Review the diff carefully.
<!-- /skill -->
Other system text.
```

### 1.5 Settings

Audit disk-usage warning threshold is the environment variable `FLEET_GATEWAY_AUDIT_WARN_BYTES` (default `104857600` = 100 MiB). `GET /admin/audit/usage` returns this value as `warn_bytes`.

---

## 2. Gateway ↔ UI API contract

All endpoints are loopback-only (`127.0.0.1`). No authentication is required beyond the loopback restriction. Content type is `application/json` unless noted.

A `policy_version` integer is incremented on every successful reload and returned by `/admin/health` and `/admin/reload`.

### 2.1 POST /admin/reload

Graceful reload of manifests and runtime overrides. In-flight streams finish on the old policy. New requests block until reload completes.

- A second reload while one is in progress returns `409 reload_in_progress`.
- New requests wait at most 200 ms; on timeout they receive `503 reload_timeout`.

**Request:** empty body or `{}`  
**Response 200:**

```json
{
  "status": "reloaded",
  "models": 6,
  "temporary_rules": 2,
  "policy_version": 42,
  "timestamp": "2026-11-21T07:00:01Z"
}
```

### 2.2 GET /admin/health

Upstream health checks use a 2 s timeout. A failed check clears `last_health_ok` until the next success.

`gateway` is one of:

- `starting` — until the first successful manifest load
- `ready` — thereafter
- `error` — unrecoverable load failure
- `restart_required` — a failed reload left the previous policy intact

**Response 200:**

```json
{
  "gateway": "ready",
  "uptime_seconds": 3600,
  "policy_version": 42,
  "requests_1h": 120,
  "denials_1h": 3,
  "upstream_errors_1h": 1,
  "requests_24h": 2400,
  "denials_24h": 15,
  "upstream_errors_24h": 4,
  "models": [
    {
      "id": "qwen3.5-9b-exp",
      "enabled": true,
      "upstream": "http://127.0.0.1:8097/v1",
      "auth_mode": "issued-loopback",
      "last_health_ok": "2026-11-21T06:59:50Z",
      "in_flight": 1,
      "max_in_flight": null
    }
  ]
}
```

### 2.3 GET /admin/audit

Query parameters: `model`, `decision`, `since`, `until`, `limit` (default 100, max 1000).

**Response 200:**

```json
{
  "records": [
    {
      "request_id": "req_01HZX…",
      "model": "qwen3.5-9b-exp",
      "endpoint": "http://127.0.0.1:8097/v1",
      "decision": "denied",
      "denial_reasons": ["tool_not_allowed:run_in_terminal"],
      "prompt_filter_mode": "marker",
      "effective_allowlist": {
        "tools": ["read_file", "grep_search"],
        "skills": ["code-review"]
      },
      "auth_mode": "issued-loopback",
      "timestamp": "2026-11-21T06:58:12Z"
    }
  ],
  "truncated": false
}
```

No prompt text, argument bytes, or bearer values are ever returned.

### 2.4 GET /admin/policy/export

**Response 200:** `Content-Type: application/yaml`

Example body:

```yaml
models:
  - id: qwen3.5-9b-exp
    tools: [read_file, grep_search]
    skills: [code-review]
    temporary:
      - { type: tool, name: run_in_terminal, until: restart }
```

### 2.5 GET /admin/policy/{model}

**Response 200:**

```json
{
  "model": "qwen3.5-9b-exp",
  "tools": ["read_file", "grep_search"],
  "skills": ["code-review"],
  "temporary": [
    { "type": "tool", "name": "run_in_terminal", "until": "restart" }
  ]
}
```

### 2.6 POST /admin/smoke

**Request:**

```json
{
  "model": "qwen3.5-9b-exp"
}
```

**Response 200:**

```json
{
  "model": "qwen3.5-9b-exp",
  "status": "pass",
  "latency_ms": 420,
  "finish_reason": "stop"
}
```

**Response 200 (failure case):**

```json
{
  "model": "qwen3.5-9b-exp",
  "status": "fail",
  "error": "upstream_auth_unavailable"
}
```

The smoke check is issued by the gateway to itself. It sends a minimal `stream: true` Chat Completions request with `max_tokens: 1` and no tools. For `issued-loopback` models the gateway uses the current comparison-file contents as the bearer. For `forwarded` models it omits the Authorization header and reports the upstream result as pass or fail.

### 2.7 GET /admin/keys

**Response 200:**

```json
{
  "keys": [
    {
      "model": "qwen3.5-9b-exp",
      "mode": "issued-loopback",
      "key_file": "/home/operator/.config/gateway/keys/model-a",
      "exists": true,
      "last_modified": "2026-11-20T15:30:00Z",
      "shared_key_group": null
    }
  ]
}
```

### 2.8 POST /admin/keys/rotate

**Request:**

```json
{
  "model": "qwen3.5-9b-exp",
  "new_key_file": "/home/operator/.config/gateway/keys/model-a.new"
}
```

The new file is written to a temporary name, fsynced, then renamed over the old path. On any failure the old file remains and the endpoint returns `500 rotation_failed`. Rotation of a shared key updates the single file; all models that reference it see the new content on their next request. Response is the same shape as `/admin/reload`.

### 2.9 POST /admin/restart

Sends `SIGTERM` to the gateway process. systemd (or the configured process supervisor) restarts it. **Response 202:**

```json
{
  "status": "accepted"
}
```

### 2.10 POST /admin/allowlist/copy

**Request:**

```json
{
  "from": "qwen4-35b-a3b-ud-q4_k_xl",
  "to": "qwen3.5-9b-exp",
  "type": "tool"
}
```

`type` is `tool` or `skill`. Writes the permanent allowlist into the target model file, leaves temporary rules unchanged, and triggers a reload. **Response 200:** the new effective list for the target model plus `policy_version`.

### 2.11 GET /admin/logs/tail

Query parameter: `lines` (default 100, max 1000).  
Reads the file path given by the environment variable `FLEET_GATEWAY_LOG` (default `$FLEET_GATEWAY_STATE_DIR/gateway.log`).  
**Response 200:** `Content-Type: text/plain` — last N lines.

### 2.12 GET /admin/audit/export

Same query parameters as `/admin/audit`. **Response 200:** JSON array of the filtered records.

### 2.13 GET /admin/audit/usage

**Response 200:**

```json
{
  "bytes": 1048576,
  "files": 3,
  "warn_bytes": 104857600
}
```

`warn_bytes` is the value of `FLEET_GATEWAY_AUDIT_WARN_BYTES` (default 100 MiB).

### 2.14 POST /admin/audit/cleanup

**Request:**

```json
{
  "older_than_days": 7
}
```

Removes rotated files older than N days. **Response 200:** `{ "removed_files": 2, "freed_bytes": 524288 }`.

### 2.15 POST /admin/test-connection

**Request:**

```json
{
  "model": "qwen3.5-9b-exp",
  "probe": "health"
}
```

`probe` is `health` or `models`. **Response 200:** `{ "status": 200, "latency_ms": 12 }` or the upstream error.

### 2.16 POST /admin/test-auth

**Request:**

```json
{
  "model": "qwen3.5-9b-exp"
}
```

Sends a deliberately wrong bearer. The gateway increments an internal `test_auth_blocked` counter and does not open a connection to the upstream. **Response 200:** `{ "status": 502, "forwarded": false }`. `forwarded: false` is true only when the counter was incremented and no upstream socket was created. The corresponding audit record includes `test_auth: true`.

### 2.17 GET /v1/models

Compatible with Keklick discovery. `owned_by` is taken from `metadata.owned_by` of the model manifest. Each alias appears as a separate entry with the same `owned_by` as the primary id.

**Response 200:**

```json
{
  "object": "list",
  "data": [
    {
      "id": "qwen3.5-9b-exp",
      "object": "model",
      "owned_by": "virtus-qwen35"
    },
    {
      "id": "qwen3.5-9b-exp-low",
      "object": "model",
      "owned_by": "virtus-qwen35"
    }
  ]
}
```

### 2.18 GET /admin/models

**Response 200:**

```json
{
  "models": [
    {
      "metadata": {
        "id": "qwen3.5-9b-exp",
        "owned_by": "virtus-qwen35",
        "aliases": ["qwen3.5-9b-exp-low"],
        "notes": "bounded one-file coder",
        "shared_key_group": null
      },
      "spec": {
        "upstream": "http://127.0.0.1:8097/v1",
        "auth": {
          "mode": "issued-loopback",
          "key_file": "/home/operator/.config/gateway/keys/model-a"
        },
        "enabled": true,
        "max_in_flight": null,
        "skill_denial_mode": "soft",
        "tool_allowlist": ["read_file", "grep_search"],
        "skill_allowlist": ["code-review", "refactor"],
        "denied_prefixes": ["experimental_"]
      }
    }
  ]
}
```

### 2.19 GET /admin/models/{id}

Returns the single full model object matching §1.1. **Response 200:** the object. **Response 404:** `unknown_model`.

### 2.20 POST /admin/models

Creates a model manifest. **Request:** full model object matching §1.1. Writes the YAML file and reloads. **Response 200:** same shape as `/admin/reload`. **Response 400:** `invalid_manifest` when required fields are missing or `auth.mode` / `skill_denial_mode` is unknown.

### 2.21 PUT /admin/models/{id}

Replaces the model manifest for `id`. **Request:** full model object. Writes the file and reloads. **Response 200:** same shape as `/admin/reload`. **Response 400:** `invalid_manifest`.

### 2.22 DELETE /admin/models/{id}

Removes the model file (and its aliases). Reloads. **Response 200:** same shape as `/admin/reload`.

### 2.23 POST /admin/models/{id}/maintenance

**Request:**

```json
{
  "enabled": false
}
```

Writes or clears the maintenance flag in runtime overrides (overrides `spec.enabled`) and reloads. **Response 200:** same shape as `/admin/reload`.

### 2.24 POST /admin/temporary-rules

**Request:**

```json
{
  "model": "qwen3.5-9b-exp",
  "type": "tool",
  "name": "run_in_terminal",
  "until": "restart"
}
```

Appends the rule to runtime overrides and reloads. **Response 200:** same shape as `/admin/reload`.

### 2.25 DELETE /admin/temporary-rules

**Request:**

```json
{
  "model": "qwen3.5-9b-exp",
  "type": "tool",
  "name": "run_in_terminal"
}
```

Removes the matching rule and reloads. **Response 200:** same shape as `/admin/reload`.

### 2.26 POST /admin/allowlist/add

**Request:**

```json
{
  "model": "qwen3.5-9b-exp",
  "type": "tool",
  "name": "grep_search"
}
```

`type` is `tool` or `skill`. Adds the name to the permanent allowlist in the model file, triggers a reload. **Response 200:** the new effective list plus `policy_version`.

### 2.27 POST /admin/allowlist/remove

**Request:**

```json
{
  "model": "qwen3.5-9b-exp",
  "type": "tool",
  "name": "grep_search"
}
```

Removes the name from the permanent allowlist, triggers a reload. **Response 200:** the new effective list plus `policy_version`.

### 2.28 GET /admin/hard-deny

**Response 200:**

```json
{
  "prefixes": ["mcp_"],
  "names": ["delegate", "runInTerminal", "run_in_terminal"]
}
```

---

## 3. Error and audit schema

### 3.1 Fail-closed error bodies

All error responses are JSON with this shape. The `model` field is present only when the error pertains to a specific model id. It is omitted for `manifest_unavailable`, `reload_in_progress`, `reload_timeout`, and `rotation_failed` when no model is involved. For `invalid_manifest` the field is included when the id is known.

```json
{
  "error": {
    "code": "unknown_model",
    "message": "No model registered for id 'foo'",
    "model": "foo"
  }
}
```

| HTTP status | `code`                      | When                                       |
| ----------- | --------------------------- | ------------------------------------------ |
| 404         | `unknown_model`             | Model id not in manifests                  |
| 400         | `stream_unsupported`        | `stream: false`                            |
| 400         | `history_tool_denied`       | History contains a disallowed tool call    |
| 400         | `invalid_manifest`          | Missing required fields or unknown enum    |
| 409         | `reload_in_progress`        | Second reload while one is running         |
| 502         | `upstream_auth_unavailable` | Missing/wrong bearer or key file           |
| 500         | `rotation_failed`           | Key rotation could not complete atomically |
| 500         | `remediation_failed`        | Prompt or tool remediation raised          |
| 503         | `manifest_unavailable`      | Cannot read manifests                      |
| 503         | `upstream_unavailable`      | No upstream configured                     |
| 503         | `model_disabled`            | Model in maintenance mode                  |
| 503         | `model_busy`                | In-flight count reached `max_in_flight`    |
| 503         | `reload_timeout`            | New request waited > 200 ms for reload     |

### 3.2 Audit JSONL record

One line per decision. File mode 0600, rotated daily or at 10 MB.

```json
{
  "request_id": "req_01HZX…",
  "client_request_id": "keklick-abc123",
  "model": "qwen3.5-9b-exp",
  "endpoint": "http://127.0.0.1:8097/v1",
  "decision": "allowed",
  "denial_reasons": [],
  "prompt_filter_mode": "marker",
  "skills_removed": ["unlisted-skill"],
  "effective_allowlist": {
    "tools": ["read_file"],
    "skills": ["code-review"]
  },
  "auth_mode": "issued-loopback",
  "test_auth": false,
  "timestamp": "2026-11-21T06:58:12Z"
}
```

**Field rules**

- `decision` is `allowed` or `denied`.
- `skill_denial_mode: soft` (default) populates `skills_removed` only and leaves `decision` unchanged. `skill_denial_mode: hard` adds `skill_denied:<id>` to `denial_reasons` and sets `decision: denied`.
- `denial_reasons` is a list of strings (`tool_not_allowed:<name>`, `skill_denied:<id>`, `auth_failed`, …). Empty when allowed.
- `skills_removed` lists identifiers of marker-matched skills that were stripped. Empty if none.
- `effective_allowlist` is the set active at decision time (optional but recommended).
- `client_request_id` is copied from an incoming `X-Request-ID` header if present.
- `test_auth` is `true` only for records produced by `/admin/test-auth`.
- Never include prompt text, argument bytes, bearer values, or key lengths.

---

These schemas are the implementation contracts. The functional specification remains the requirements document; the management UI proposal remains the operator-experience document. With these artifacts, coding can begin.

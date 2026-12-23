# Fleet Gateway Functional Specification

**Status:** Current. Based on `docs/fleet-gateway-management-ui-proposal.md`.  
**Target:** Local Virtus fleet + Keklick Copilot Custom Endpoints 1.2.13  
**Gateway:** `http://127.0.0.1:8110/v1` (loopback only)

User units, not enabled by this tree: `deploy/local-quadro/virtus-fleet-gateway.service` and `deploy/local-quadro/virtus-fleet-gateway-ui.service`. Both need `PYTHONPATH=src`. The gateway unit sets `TimeoutStopSec=210`. Do not set `FLEET_GATEWAY_WORKER=1`.

## 1. Purpose

The Fleet Gateway is a loopback-only OpenAI Chat Completions proxy. It sits between Keklick Copilot Custom Endpoints and the local fleet model servers. It routes requests by HTTP model id, applies operator-controlled tool policy, sanitizes streamed tool calls, and forwards all other content unchanged so that model APIs, configurations, and emissions reach Keklick intact.

The local management UI is the primary control surface. Operators use it to register models, set allowlists (including temporary rules), manage keys, view health and audit, and perform maintenance. The gateway loads and enforces the manifests and runtime overrides that it writes in response to admin endpoints called by the UI.

## 2. Keklick integration contract

Keklick (`keklick1337.keklick-copilot`) registers a VS Code `LanguageModelChatProvider`. For models configured with `apiMode: openai` it:

- Posts to `POST {baseUrl}/chat/completions` with `stream: true`.
- Converts VS Code tool names to `tools[].function.name` using the wire name (`toolReferenceName ?? id`).
- Buffers streamed `choices[0].delta.tool_calls` by `index` and `id`. A tool call is emitted to VS Code only after the accumulated arguments form valid JSON.
- Forwards an `Authorization: Bearer …` header obtained from VS Code SecretStorage (keyed by the model’s `owned_by`) or from a file/URL key source.
- Supports vision (`image_url` parts), reasoning/thinking blocks, and usage statistics that feed Copilot’s context-usage indicator.
- Owns agent execution, worktrees, command approval, nesting, and terminal. The gateway never starts agents, owns child state, or rewrites prompts.

### Gateway obligations to Keklick

- Accept the exact request shape Keklick sends (messages array, tools array, `stream: true`, image parts, extra provider fields).
- Return a standards-compliant SSE stream that Keklick’s streaming assembler can consume.
- Preserve `finish_reason`, usage fields, and any thinking/reasoning content the upstream emits.
- Never invent synthetic tool results and never rewrite system or user text.
- When one or more tool calls in a response are denied, emit no `delta.tool_calls` for any of them and a single safe text refusal; set `finish_reason: stop`.

Pointing a model’s `baseUrl` in `customcopilot.models` at `http://127.0.0.1:8110/v1` is the only integration step required. No Keklick fork is needed for routing, tool filtering, or stream sanitization.

## 3. Functional requirements

### 3.1 Routing and model registry

- Resolve the HTTP `model` field to exactly one upstream endpoint.
- Support Lightning effort aliases (`-off`, `-minimal`, `-low`, `-medium`, `-high`, `-max`) that share a single upstream and a single policy family. Aliases are a first-class list in the model manifest; each is registered as an additional model id sharing the same spec and appears as a separate entry in `GET /v1/models`.
- Honor UI-driven model registrations: add, edit (upstream URL, auth mode, notes), disable (maintenance mode), and delete. These operations are performed through the admin endpoints defined in the schemas document. The UI reads full model objects via `GET /admin/models` and `GET /admin/models/{id}`.
- `GET /v1/models` returns the current live set of registered models so Keklick discovery continues to work. `owned_by` is taken from `metadata.owned_by`. Response shape is defined in the schemas document.
- A disabled model returns a clear error status instead of a timeout or hang. A runtime maintenance flag overrides `spec.enabled`.
- If two files claim the same id or alias the gateway refuses to start and logs the conflict.
- When `max_in_flight` is set and the in-flight count reaches that limit, the gateway returns `503 model_busy`.

### 3.2 Tool policy

- Filter the inbound `tools[]` array to the intersection of the model’s current allowlist and the tools present in the request.
- Remove denied tools entirely; do not leave empty or placeholder schemas.
- Support temporary allow rules written through the admin endpoints (“until next restart” or “until a specific timestamp”). The gateway must honor them on the next request after reload.
- Global hard-deny categories (delegation tools, terminal, notebook, `mcp_*`) apply to tool names only. They are displayed and warned in the UI. Matching is case-sensitive exact name or prefix, applied after the allowlist union. The current hard-deny set is available via `GET /admin/hard-deny`.
- If the assistant history contains a `tool_calls` entry whose name is outside the effective allowlist (or whose call id was not previously approved), return `400 history_tool_denied` and do not forward the request.
- An empty allowlist means the upstream request is sent with no `tools` field.
- Individual tool or skill names may be added or removed via `POST /admin/allowlist/add` and `POST /admin/allowlist/remove`.

### 3.3 Skill filtering

Skills are injected by Keklick/Copilot as system-message text or instruction blocks (typically from `SKILL.md` folders or agent frontmatter). The gateway does not rewrite arbitrary system text and does not require a provenance envelope.

**Interim mechanism (v1):**

- The management UI maintains a per-model skill allowlist (skill identifiers).
- When a request arrives, the gateway scans system-role messages only for canonical markers: start `<!-- skill:NAME -->`, end `<!-- /skill -->`, where `NAME` matches `[a-zA-Z0-9_-]+`. No nesting, no escaping.
- Any skill block whose identifier is not on the model’s allowlist is removed from the system message before forwarding.
- Markers outside system-role messages are ignored and left untouched.
- Malformed or unclosed markers are treated as unmarked text (passthrough). The audit record notes `skill_filter_mode: marker` or `passthrough`.
- Temporary skill allow rules add the name to the effective allowlist until expiry. On reload the new effective set is used for subsequent requests only.
- `spec.skill_denial_mode` controls the audit outcome. `soft` (default) populates `skills_removed` only and leaves `decision` unchanged. `hard` adds `skill_denied:<id>` to `denial_reasons` and sets `decision: denied`.
- Skill identifiers are not subject to hard-deny.

**Marker injection:**

Marker injection is out of scope for the gateway. A separate, optional preprocessor (or Keklick configuration) must wrap skill content with the canonical markers before the request reaches `:8110`. Until that preprocessor exists, skill filtering remains inert. The UI must display this limitation on the skill-allowlist screen. The exact banner text and placement are in `docs/fleet-gateway-ui-design.md`.

**Future path:**

- When a provider provenance envelope becomes available, the same UI allowlist can be applied to tagged fragments without marker scanning. Until then, marker-based removal is the only supported method.

This approach gives the operator per-model control over which skills reach a model without violating the no-rewrite rule for unmarked text and without requiring a Keklick fork.

### 3.4 Stream sanitizer

- Buffer `delta.tool_calls` by index and id until both name and arguments are complete.
- If a tool call's name is not allowed, omit that call from the emitted payload and record `tool_not_allowed:<name>`. Keep every other complete, allowed call in the same response.
- Emit one text refusal and set `finish_reason: stop` only when no complete allowed call remains.
- Responses that contain at least one allowed tool call may use `finish_reason: tool_calls`. A stripped name does not by itself set `decision: denied`.
- Validate accumulated arguments as JSON. Drop a malformed call with a reason code; do not log argument bytes.
- Pass all non-tool content (text deltas, thinking/reasoning blocks, image parts, usage objects) through unchanged.

### 3.5 Auth

- `forwarded`: require the incoming `Authorization` header and forward that exact value. If the header is missing, return `502 upstream_auth_unavailable` and do not call the upstream.
- `issued-loopback` (used by Qwen3.5): perform a constant-time comparison against the comparison file managed by the UI. Strip the `Authorization` header before forwarding to the upstream. A missing file, missing Bearer prefix, second line, or mismatched bearer returns `502 upstream_auth_unavailable` and is not forwarded. Reread the file on each request.
- If the comparison file disappears or becomes unreadable, the next request returns `502 upstream_auth_unavailable` and the event is audited as `auth_failed`.
- Never log bearer values, key bytes, or key lengths.
- Models may share a key file via an optional `shared_key_group`. Rotation of a shared key updates the single file; all referencing models see the new content on their next request.

### 3.6 Prompt and message passthrough

- Copy system, user, assistant, and tool messages unchanged, including any `image_url` parts and image tool-result parts, except for skill blocks removed under section 3.3.
- Do not rewrite unmarked system text.
- Record `prompt_filter_mode` (`passthrough` or `marker`) and any skill denials in the audit record.

### 3.7 Fail-closed statuses

| Condition                           | Status                          |
| ----------------------------------- | ------------------------------- |
| Unknown model                       | `404 unknown_model`             |
| `stream: false`                     | `400 stream_unsupported`        |
| Missing or unreadable manifest      | `503 manifest_unavailable`      |
| No upstream configured              | `503 upstream_unavailable`      |
| Missing or wrong required auth      | `502 upstream_auth_unavailable` |
| History tool call outside allowlist | `400 history_tool_denied`       |
| Invalid model body                  | `400 invalid_manifest`          |
| Second reload while one runs        | `409 reload_in_progress`        |
| New request waited > 200 ms         | `503 reload_timeout`            |
| Model in maintenance mode           | `503 model_disabled`            |
| In-flight limit reached             | `503 model_busy`                |
| Key rotation failed                 | `500 rotation_failed`           |

### 3.8 Management UI surface (gateway support)

The management UI is loopback-only and listens on `127.0.0.1:8111`. Page inventory, form fields, success and error states, and operator flows are defined in `docs/fleet-gateway-ui-design.md`. The gateway exposes the endpoints defined in `docs/fleet-gateway-schemas.md`, including:

- Graceful reload of manifests (active streams are not aborted). In-flight streams finish on the old policy. New requests wait at most 200 ms.
- Health summary with process state (`starting`, `ready`, `error`, `restart_required`), in-flight counts, and metrics (1 h / 24 h volume, denials, upstream errors) per model.
- Filterable audit query (model, decision, reason codes, timestamp, effective allowlist). No prompt text or argument bytes are returned.
- Export of the current effective policy as YAML and per-model effective allowlist as JSON.
- Full model read (`GET /admin/models`, `GET /admin/models/{id}`) so the UI can edit without guessing.
- Smoke-check helper that issues a minimal streaming request to a selected model and returns pass/fail.
- Visibility of key-file paths and last-modified times; support for atomic rotation of the comparison file.
- Skill allowlist editor (same interaction pattern as tool allowlists) with a persistent warning that filtering is marker-based and requires an external preprocessor.
- Model create/update/delete, maintenance toggle, temporary-rule add/remove, and single-item allowlist add/remove endpoints.
- Force-restart, allowlist copy, log tail, audit export, disk-usage (with `warn_bytes`), and cleanup endpoints.
- Test-connection, deliberate wrong-bearer test, and hard-deny set endpoints.

All policy, model registration, key, and skill-allowlist changes are performed by the UI calling the admin endpoints. The gateway writes the manifests and reloads. The gateway does not implement the UI itself.

A temporary rule that expires mid-stream is not re-evaluated; the stream finishes under the policy that was active when the request began.

### 3.9 Audit and observability

- Write one JSONL record per decision containing at minimum: `request_id`, `model`, `endpoint`, `decision`, `denial_reasons`, `prompt_filter_mode`, `auth_mode`, `timestamp`. Optional but recommended: `effective_allowlist`, `client_request_id` (copied from `X-Request-ID` if present), `skills_removed`.
- Rotate by day and by size. File mode `0600`. Accessible on loopback only.
- Provide the raw data needed for a simple metrics strip (request volume, denial rate, upstream error count) over the last hour and last day.
- Skill stripping outcome is controlled by `spec.skill_denial_mode` (see §3.3).
- The UI must surface disk-usage warnings when `/admin/audit/usage` `bytes` exceeds `warn_bytes` (from `FLEET_GATEWAY_AUDIT_WARN_BYTES`, default 100 MiB).

## 4. Non-goals (v1)

- Arbitrary prompt-fragment filtering that requires a provider provenance envelope.
- Agent lifecycle ownership, worktree management, or terminal execution.
- A non-streaming sanitizer.
- A second VS Code language-model provider.
- Any change that requires forking Keklick solely to achieve routing, tool filtering, skill marker removal, or stream sanitization.
- Marker injection (owned by an optional external preprocessor).

## 5. Acceptance criteria

- A Keklick model whose `baseUrl` points at `:8110` streams text and allowed tool calls exactly as it would against the raw upstream.
- Denied tool calls never appear in Keklick’s tool-call buffer.
- Image parts, thinking/reasoning blocks, and usage fields survive the round trip unchanged.
- An allowlist change (tools or skills) made in the UI takes effect on the next request after a graceful reload.
- Auth failures return the documented status and never reach the upstream.
- `GET /v1/models` and health checks remain compatible with Keklick’s model discovery and health expectations. `owned_by` matches the model manifest. Aliases appear as separate entries.
- Temporary allow rules expire as configured and are reflected in the effective policy shown by the UI.
- A skill block bearing a recognized canonical marker and an identifier not on the model’s allowlist is removed from the system message before the request is forwarded; unmarked text and markers outside system-role messages are left intact. The decision follows `skill_denial_mode`.
- A second reload while one is in progress returns 409; a new request that waits longer than 200 ms returns 503.
- Model create, update, delete, maintenance toggle, and temporary-rule changes made through the admin endpoints take effect after the automatic reload.
- The UI can read a full model object, add or remove a single allowlist entry, and see process state and audit warn threshold without parsing files.
- An operator can add a tool, edit a model, and reload, and each action shows a flash containing the new policy version.
- The skill limitation banner is visible on the model detail page above the skill list.

## 6. Relationship to other documents

- This specification is the current functional contract for the gateway.
- It is derived from the user stories and direction in `docs/fleet-gateway-management-ui-proposal.md`.
- Exact shapes for manifests, admin endpoints, errors, and audit records are in `docs/fleet-gateway-schemas.md`.
- Screen-level design is in `docs/fleet-gateway-ui-design.md`.
- The earlier architecture document has been moved to `docs/archive/fleet-gateway-proposal.md` and is retained for historical reference only.

## 7. Operational contract

The gateway and the management UI are two processes. Both bind loopback only.

**Start order**

1. Start the gateway: `uv run python -m fleet_gateway.server` (listens on `127.0.0.1:8110`).
2. Start the UI: `cd fleet-gateway-ui && uv run python -m fleet_gateway_ui.server` (listens on `127.0.0.1:8111`).

**Environment variables**

| Variable                         | Process | Default                                  | Purpose                                            |
| -------------------------------- | ------- | ---------------------------------------- | -------------------------------------------------- |
| `FLEET_GATEWAY_STATE_DIR`        | gateway | `~/.local/state/virtus/fleet-gateway`    | Directory for audit, catalog, capture, and the log |
| `FLEET_GATEWAY_MANIFESTS`        | gateway | `manifests/` (repo root)                | Manifest directory                                 |
| `FLEET_GATEWAY_AUDIT`            | gateway | `$FLEET_GATEWAY_STATE_DIR/audit.jsonl`   | Audit JSONL path                                   |
| `FLEET_GATEWAY_CATALOG`          | gateway | beside the audit file, `catalog.sqlite`  | Seen tool and skill names                          |
| `FLEET_GATEWAY_CAPTURE`          | gateway | `$FLEET_GATEWAY_STATE_DIR/capture.jsonl` | Full chat capture                                  |
| `FLEET_GATEWAY_LOG`              | gateway | `$FLEET_GATEWAY_STATE_DIR/gateway.log`   | Log file for `/admin/logs/tail`                    |
| `FLEET_GATEWAY_AUDIT_WARN_BYTES` | gateway | `104857600`                              | Audit warning threshold                            |
| `FLEET_GATEWAY_URL`              | UI      | `http://127.0.0.1:8110`                  | Gateway base URL the UI calls                      |
| `FLEET_GATEWAY_PORT`             | gateway | `8110`                                   | Listen port (test override)                        |

**Healthy process pair**

- `GET http://127.0.0.1:8110/admin/health` returns 200 with `gateway: ready`.
- `GET http://127.0.0.1:8111/` returns 200 and renders the Overview page.
- The UI Overview shows the same `policy_version` as `/admin/health`.

**Failure modes the operator sees**

- Gateway down: UI Overview shows the error page `cannot reach gateway at {url}: {exception}`.
- UI down: browser cannot connect to `:8111`. Gateway continues to serve chat.
- Manifest load failure: gateway `gateway` field is `error` or `restart_required`.

This specification keeps the gateway a thin, deterministic enforcer while making the management UI the place where operators control models, policy, keys, skills, and maintenance. It ensures full compatibility with Keklick’s Chat Completions path, tool wire format, and streaming assembly, and adds practical per-model skill control via marker-based filtering.

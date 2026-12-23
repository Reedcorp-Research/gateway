# gateway

A loopback-only OpenAI Chat Completions mediation proxy for local AI fleets.

The gateway sits between your IDE/agent client and your inference servers on
`127.0.0.1:8110`. Every request passes through it before reaching any
upstream. It is a fail-closed filtering layer:

- **Routing** — one HTTP model id maps to one upstream, declared in YAML
  manifests. No code changes to add a model.
- **Auth** — `forwarded` (pass the caller's bearer through) or
  `issued-loopback` (check against a local key file, then strip).
- **Tool and skill filtering** — per-model allowlists; denied tool calls are
  dropped from streamed responses by the SSE sanitizer.
- **Audit** — one JSONL record per decision, with prompt and credential
  material stripped.
- **Admin API** — 28 endpoints for models, allowlists, keys, and audit, plus
  a management UI as a separate client.

## Quickstart

```
uv sync
cp manifests/endpoints.yaml.example manifests/endpoints.yaml
# edit endpoints.yaml and add manifests/models/*.yaml for your servers
uv run python -m fleet_gateway.server
curl -sf http://127.0.0.1:8110/v1/models
```

Or with Docker Compose:

```
cd compose && docker compose -f docker-compose.gateway.yml up -d --build
```

## Documentation

- [docs/functional-specification.md](docs/functional-specification.md) — the functional contract
- [docs/schemas.md](docs/schemas.md) — manifest and API schemas
- [docs/deployment.md](docs/deployment.md) — deployment and configuration
- [SECURITY.md](SECURITY.md) — reporting and design invariants
- [CONTRIBUTING.md](CONTRIBUTING.md) — branch model and release process

## Security model

Loopback bind only. Keys are referenced by path, never stored. Auth failures
return 502 and never reach the upstream. Audit records strip prompts,
messages, arguments, and credentials. See `SECURITY.md`.

## License

MIT — see [LICENSE](LICENSE).

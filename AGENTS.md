# Agent and contributor instructions

Read `CODING_STANDARDS.md` before editing any code. Summary of the rules
that matter most:

## Before committing

```
uv sync
uv run pytest
uv run ruff check src tests
```

All three must pass. Lint config is `.ruff.toml`; Python 3.12+.

## Code rules

- Relative imports only within `src/fleet_gateway/`. The package must stay
  importable standalone; do not add imports that reach outside the repo.
- No secret material in code, manifests, tests, or docs. Manifests store key
  file **paths** only.
- The gateway binds loopback only (`127.0.0.1`). Do not add a non-loopback
  listener or option.
- Runtime state (audit, catalog, capture, log) goes through `paths.py` and
  its environment overrides. Do not write state relative to the process
  working directory.
- Manifest schema changes require updating `docs/schemas.md` in the same PR.

## Tests

- `uv run pytest` from the repo root, using the repo's own venv.
- Never write to a real state directory from a test. Use `tmp_path` or the
  `FLEET_GATEWAY_*` path overrides against temp dirs.
- Container tests are opt-in via `FLEET_GATEWAY_CONTAINER_E2E=1` and use
  alternate ports; keep it that way.
- Reuse `tests/fixtures/mock_upstream.py` for upstream simulation.

## Manifests

- Only `*.yaml.example` files are committed under `manifests/`. Real
  manifests are operator configuration and are gitignored.
- Example manifests use placeholder ids and `127.0.0.1` or
  `example.internal` upstreams. No internal addresses, no personal absolute
  paths.

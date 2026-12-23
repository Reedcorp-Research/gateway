# Contributing

## Branch model

- `main` is the protected default branch. It is always green: CI must pass
  before merge and force-push is disabled.
- Development happens on short-lived `feat/*` (or `fix/*`) branches.
- Open a PR against `main`. CI runs `pytest`, `ruff check src tests`, and
  the publication-safety scan on every PR.

## Releases

- A tag `v*` on `main` is a release. Tag only from commits that passed CI.
- Deployment checkouts use tags, not branch heads. What runs in production
  is always a tagged, reproducible commit.

## Pull requests

- One coherent change per PR.
- Manifest schema changes update `docs/schemas.md` in the same PR.
- No secrets, internal addresses, or personal absolute paths in any file.
  The CI publication scan enforces this; do not try to work around it.
- New behavior gets a test next to the existing suite in `tests/`.

## Local development

```
git clone https://github.com/Reedcorp-Research/gateway.git
cd gateway
uv sync
uv run pytest
```

The gateway binds `127.0.0.1:8110` by default and reads manifests from the
directory named by `FLEET_GATEWAY_MANIFESTS` (default `manifests/`). Copy
`manifests/*.example` as a starting point for local configuration.

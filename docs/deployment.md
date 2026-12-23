# Deployment

## Requirements

- Python 3.12+ (or Docker)
- A manifests directory matching `docs/schemas.md`
- An admin token file (mode 0600) if the admin API is used
- Loopback-only networking

## Run from source

```
uv sync
FLEET_GATEWAY_MANIFESTS=./manifests \
uv run python -m fleet_gateway.server
```

Listens on `127.0.0.1:8110`. Runtime state (audit, catalog, capture, log)
defaults to `~/.local/state/virtus/fleet-gateway` and can be relocated with
`FLEET_GATEWAY_STATE_DIR` or the individual `FLEET_GATEWAY_AUDIT`,
`FLEET_GATEWAY_CATALOG`, `FLEET_GATEWAY_CAPTURE`, and `FLEET_GATEWAY_LOG`
variables.

## Run with Docker Compose

```
cd compose
docker compose -f docker-compose.gateway.yml up -d --build
```

The compose file uses host networking and a non-root user. Mounts for
manifests, keys, state, and the admin token file are documented inline;
adjust the host paths for your machine or supply an override file.

## Configuration

| Variable                         | Default                               | Meaning                      |
| -------------------------------- | ------------------------------------- | ---------------------------- |
| `FLEET_GATEWAY_MANIFESTS`        | `manifests/`                          | Manifest directory           |
| `FLEET_GATEWAY_STATE_DIR`        | `~/.local/state/virtus/fleet-gateway` | State root                   |
| `FLEET_GATEWAY_ADMIN_TOKEN_FILE` | —                                     | Admin API token file (0600)  |
| `FLEET_GATEWAY_AUDIT_WARN_BYTES` | 104857600                             | Audit size warning threshold |

## Verification

```
curl -sf http://127.0.0.1:8110/v1/models
```

Expected: a JSON list of the model ids from your manifests. A model whose
upstream is down may still be listed; listing reflects manifests, not health.

## Upgrading

Check out the release tag, rebuild, and restart:

```
git fetch --tags && git checkout v0.x.y
docker compose -f compose/docker-compose.gateway.yml up -d --build
```

State, keys, and manifests are external to the repository and survive
upgrades untouched. Reload manifests without a restart via
`POST /admin/reload`.

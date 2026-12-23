"""Fleet Gateway process entrypoint.

Loopback-only ASGI proxy on 127.0.0.1:8110 per docs/fleet-gateway-system-map.md
and docs/fleet-gateway-schemas.md §2. The management UI is a separate client on
:8111 and is not part of this process.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import uvicorn

from .app import create_app
from .paths import resolve_runtime_paths

HOST = "127.0.0.1"


def log_config(path: Path) -> dict:
    """Uvicorn logging config that also appends to the durable log file.

    Passing this to ``uvicorn.run`` matters. Uvicorn installs its own config
    at startup and would drop a handler attached earlier.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    path.chmod(0o600)
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
                # Local time of the process, with the offset. The container must
                # have TZ or /etc/localtime or this is UTC.
                "datefmt": "%Y-%m-%d %H:%M:%S%z",
            },
        },
        "handlers": {
            "file": {
                "class": "logging.FileHandler",
                "filename": str(path),
                "formatter": "default",
                "encoding": "utf-8",
            },
            "stderr": {
                "class": "logging.StreamHandler",
                "formatter": "default",
                "stream": "ext://sys.stderr",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO"},
            "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "fleet_gateway": {"handlers": ["file", "stderr"], "level": "INFO", "propagate": False},
        },
    }


def supervise() -> None:
    """Own the gateway worker. Exit 75 from the worker starts the next one."""
    current: dict[str, subprocess.Popen | None] = {"proc": None}

    def _stop(signum: int, _frame) -> None:
        proc = current["proc"]
        if proc is not None and proc.poll() is None:
            proc.terminate()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while True:
        env = os.environ.copy()
        env["FLEET_GATEWAY_WORKER"] = "1"
        proc = subprocess.Popen([sys.executable, "-m", "fleet_gateway.server"], env=env, cwd=os.getcwd())
        current["proc"] = proc
        code = proc.wait()
        current["proc"] = None
        if code != 75:
            raise SystemExit(code)


def serve() -> int:
    if os.environ.get("FLEET_GATEWAY_MANIFESTS"):
        manifests = Path(os.environ["FLEET_GATEWAY_MANIFESTS"])
    elif Path("fleet-gateway/manifests").is_dir():
        manifests = Path("fleet-gateway/manifests")
    else:
        manifests = Path("manifests")
    paths = resolve_runtime_paths()
    os.environ["FLEET_GATEWAY_LOG"] = str(paths["log"])
    os.environ.setdefault("FLEET_GATEWAY_CATALOG", str(paths["catalog"]))
    os.environ.setdefault("FLEET_GATEWAY_WORKER", "1")
    port = int(os.environ.get("FLEET_GATEWAY_PORT", "8110"))
    if HOST != "127.0.0.1":
        raise SystemExit("gateway must bind to 127.0.0.1; admin is loopback-only")
    app = create_app(manifests, paths["audit"], paths["capture"])
    config = uvicorn.Config(
        app,
        host=HOST,
        port=port,
        log_level="info",
        log_config=log_config(paths["log"]),
        timeout_graceful_shutdown=180,
    )
    server = uvicorn.Server(config)
    app.state.server = server
    app.state.exit_code = 0
    server.run()
    return int(app.state.exit_code)


def main() -> None:
    if os.environ.get("FLEET_GATEWAY_WORKER") != "1":
        supervise()
        return
    sys.exit(serve())


if __name__ == "__main__":
    main()

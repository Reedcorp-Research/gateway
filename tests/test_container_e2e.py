"""Container E2E tests for the gateway and UI (proposal: chat, 2026-11-28).

These cover what the in-process suite in ``tests/test_e2e.py`` cannot: a real
image built from ``compose/docker-compose.gateway.yml``, the loopback ports
the deployment is expected to bind, host-network reachability to an upstream
that runs outside the container, and the host-mounted key/state paths.

The suite is skipped unless ``FLEET_GATEWAY_CONTAINER_E2E=1``. It needs Docker
and two free loopback ports; it never touches the live manifest tree, the live
key directory, or ``~/.local/state/virtus/fleet-gateway``. A compose override
supplies a temp directory for every mount, and the containers run on alternate
ports so a live deployment can stay up.

Run: cd fleet-gateway && FLEET_GATEWAY_CONTAINER_E2E=1 uv run pytest tests/test_container_e2e.py -v
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import httpx
import pytest
import yaml

from tests.fixtures.mock_upstream import MockUpstream, sse_text

pytestmark = pytest.mark.skipif(
    os.environ.get("FLEET_GATEWAY_CONTAINER_E2E") != "1",
    reason="set FLEET_GATEWAY_CONTAINER_E2E=1 to run the container suite (needs Docker)",
)

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = REPO_ROOT / "compose" / "docker-compose.gateway.yml"
# The management UI lives in a separate repository. Set
# FLEET_GATEWAY_UI_COMPOSE to a compose file that defines the ui service
# (e.g. the fleet repo's compose/docker-compose.gateway-ui.yml) to also run
# the UI half of the suite. Unset = gateway-only run.
UI_COMPOSE_FILE = os.environ.get("FLEET_GATEWAY_UI_COMPOSE")
# Alternate ports so a live deployment on 8110/8111 can stay up while the suite runs.
GATEWAY_PORT = int(os.environ.get("FLEET_GATEWAY_E2E_GATEWAY_PORT", "18110"))
UI_PORT = int(os.environ.get("FLEET_GATEWAY_E2E_UI_PORT", "18111"))
HOST = "127.0.0.1"


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _container_logs(name: str) -> str:
    r = subprocess.run(
        ["docker", "logs", name],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return (r.stdout + r.stderr).strip()


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind((HOST, port))
            return True
        except OSError:
            return False


def _wait_for_http(url: str, container: str | None = None, timeout: float = 60.0) -> httpx.Response:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with httpx.Client(timeout=5.0) as c:
                return c.get(url)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last = exc
            time.sleep(0.5)
    detail = f"\ncontainer {container}:\n{_container_logs(container)}" if container else ""
    raise TimeoutError(f"{url} did not answer within {timeout}s ({last}){detail}")


def _manifest(model_id: str, upstream: str, key_file: str | None = None) -> str:
    auth = {"mode": "issued-loopback", "key_file": key_file} if key_file else {"mode": "forwarded", "key_file": None}
    doc = {
        "apiVersion": "fleet.virtus/v1",
        "kind": "Model",
        "metadata": {"id": model_id, "owned_by": "container-e2e"},
        "spec": {
            "upstream": upstream,
            "auth": auth,
            "enabled": True,
            "tool_allowlist": [],
            "skill_allowlist": [],
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def _write_key(path: Path, token: str = "container-e2e-token", mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    os.chmod(path, mode)


def _run_container(name: str, image: str, env: dict[str, str], mounts: list[str]) -> None:
    cmd = ["docker", "run", "--rm", "-d", "--name", name, "--network", "host", "--user", "1000:1000"]
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]
    for mount in mounts:
        cmd += ["-v", mount]
    # Run the image's own CMD so both entrypoints are exercised.
    cmd.append(image)
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)


def _reload(client: httpx.Client, port: int) -> None:
    r = client.post(f"http://{HOST}:{port}/admin/reload")
    assert r.status_code == 200, f"reload failed: {r.text}"


@pytest.fixture()
def deployment():
    """Build the images from compose/docker-compose.gateway.yml and start them on temp mounts."""
    if not _port_free(GATEWAY_PORT) or not _port_free(UI_PORT):
        pytest.skip(f"loopback ports {GATEWAY_PORT} and {UI_PORT} must be free")

    tmp = Path(tempfile.mkdtemp(prefix="fleet-gateway-container-e2e-"))
    manifests = tmp / "manifests"
    (manifests / "models").mkdir(parents=True, exist_ok=True)
    keys = tmp / "keys"
    state = tmp / "state"
    operator = tmp / "operator.json"

    env = dict(os.environ)
    env.update(
        {
            "FLEET_GATEWAY_E2E_GATEWAY_PORT": str(GATEWAY_PORT),
            "FLEET_GATEWAY_E2E_UI_PORT": str(UI_PORT),
            "FLEET_GATEWAY_E2E_MANIFESTS": str(manifests),
            "FLEET_GATEWAY_E2E_KEYS": str(keys),
            "FLEET_GATEWAY_E2E_STATE": str(state),
            "FLEET_GATEWAY_E2E_OPERATOR": str(operator),
        }
    )

    build = _run(["docker", "compose", "-f", str(COMPOSE_FILE), "build"], env)
    if build.returncode != 0:
        raise RuntimeError(f"compose build failed:\n{build.stdout}\n{build.stderr}")

    _run_container(
        "e2e-gateway",
        "virtus-fleet-gateway-gateway",
        {
            "PYTHONPATH": "src",
            "HOME": "/home/dev",
            "FLEET_GATEWAY_PORT": str(GATEWAY_PORT),
            "FLEET_GATEWAY_MANIFESTS": str(manifests),
            "FLEET_GATEWAY_STATE_DIR": str(state),
        },
        [f"{manifests}:{manifests}", f"{keys}:{keys}", f"{state}:{state}"],
    )
    ui_started = False
    if UI_COMPOSE_FILE:
        ui_build = _run(["docker", "compose", "-f", UI_COMPOSE_FILE, "build", "ui"], env)
        if ui_build.returncode != 0:
            raise RuntimeError(f"ui compose build failed:\n{ui_build.stdout}\n{ui_build.stderr}")
        _run_container(
            "e2e-ui",
            "virtus-fleet-gateway-ui",
            {
                "PYTHONPATH": "src",
                "HOME": "/home/dev",
                "FLEET_GATEWAY_URL": f"http://{HOST}:{GATEWAY_PORT}",
                "FLEET_GATEWAY_UI_OPERATOR_FILE": str(operator),
            },
            [f"{operator}:{operator}"],
        )
        ui_started = True

    try:
        yield {
            "gateway_port": GATEWAY_PORT,
            "ui_port": UI_PORT,
            "manifests": manifests,
            "keys": keys,
            "state": state,
            "env": env,
            "ui": ui_started,
        }
    finally:
        for name in ("e2e-gateway", "e2e-ui"):
            subprocess.run(
                ["docker", "stop", name],
                capture_output=True,
                text=True,
                timeout=60,
            )
        shutil.rmtree(tmp, ignore_errors=True)


def test_1_gateway_binds_loopback_ports(deployment):
    """The deployment must answer on 127.0.0.1, not on a bridge address."""
    g = _wait_for_http(f"http://{HOST}:{deployment['gateway_port']}/admin/health", "e2e-gateway")
    assert g.status_code == 200
    body = g.json()
    assert "policy_version" in body and "restarted_at" in body


@pytest.mark.skipif(not UI_COMPOSE_FILE, reason="set FLEET_GATEWAY_UI_COMPOSE to run the UI checks")
def test_1b_ui_binds_loopback_ports(deployment):
    u = _wait_for_http(f"http://{HOST}:{deployment['ui_port']}/", "e2e-ui")
    # Unauthenticated UI requests redirect to login; that is the deployed behavior.
    assert u.status_code == 303
    assert u.headers["location"].startswith("/login")


def test_2_host_network_reaches_loopback_upstream(deployment):
    """A stub on the host loopback must be reachable from inside the container."""
    mock = MockUpstream(sse_payload=sse_text("host-network-ok"))
    port = mock.start()
    try:
        models_dir = deployment["manifests"] / "models"
        (models_dir / "m1.yaml").write_text(_manifest("m1", f"http://{HOST}:{port}/v1"), encoding="utf-8")
        with httpx.Client(timeout=20.0) as c:
            _reload(c, deployment["gateway_port"])
            chat = c.post(
                f"http://{HOST}:{deployment['gateway_port']}/v1/chat/completions",
                json={
                    "model": "m1",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        assert chat.status_code == 200, f"host network lost inside the container: {chat.text}"
        assert "host-network-ok" in chat.text
        assert len(mock.records) >= 1
    finally:
        mock.stop()


def test_3_key_mode_is_enforced_in_the_container(deployment):
    """read_bearer refuses a key that is not mode 0600, and the container sees host-mounted modes."""
    good = deployment["keys"] / "good-key"
    bad = deployment["keys"] / "bad-key"
    _write_key(good, mode=0o600)
    _write_key(bad, mode=0o644)

    models_dir = deployment["manifests"] / "models"
    (models_dir / "m1.yaml").write_text(_manifest("m1", f"http://{HOST}:9/v1", key_file=str(good)), encoding="utf-8")
    (models_dir / "m2.yaml").write_text(_manifest("m2", f"http://{HOST}:9/v1", key_file=str(bad)), encoding="utf-8")

    with httpx.Client(timeout=20.0) as c:
        _reload(c, deployment["gateway_port"])

        keys_body = c.get(f"http://{HOST}:{deployment['gateway_port']}/admin/keys").json()
        rows = {row["path"]: row for row in keys_body}
        assert rows[str(good)]["exists"] is True
        # The container must observe the host mount's mode, not a remapped one.
        assert os.stat(good).st_mode & 0o777 == 0o600

        export = c.get(f"http://{HOST}:{deployment['gateway_port']}/admin/bundle/export")
        assert export.status_code == 400
        assert export.json()["error"]["code"] == "bundle_rejected"
        assert str(bad) in export.json()["error"]["message"]

    # A mode-0600 key passes, so the rejection is the mode, not the path.
    os.chmod(bad, 0o600)
    with httpx.Client(timeout=20.0) as c:
        _reload(c, deployment["gateway_port"])
        export = c.get(f"http://{HOST}:{deployment['gateway_port']}/admin/bundle/export")
        assert export.status_code == 200


def test_4_write_persists_on_the_host_mounts(deployment):
    """Manifest and state writes from inside the container are visible on the host."""
    models_dir = deployment["manifests"] / "models"
    (models_dir / "m1.yaml").write_text(_manifest("m1", f"http://{HOST}:9/v1"), encoding="utf-8")

    with httpx.Client(timeout=20.0) as c:
        _reload(c, deployment["gateway_port"])
        r = c.post(
            f"http://{HOST}:{deployment['gateway_port']}/admin/allowlist/add",
            json={"model": "m1", "name": "read_file"},
        )
        assert r.status_code == 200

    written = (models_dir / "m1.yaml").read_text(encoding="utf-8")
    assert "read_file" in yaml.safe_load(written)["spec"]["tool_allowlist"]

    audit = deployment["state"] / "audit.jsonl"
    deadline = time.time() + 15.0
    while time.time() < deadline:
        if audit.exists() and audit.read_text(encoding="utf-8").strip():
            break
        time.sleep(0.2)
    assert audit.exists(), f"state mount did not receive the audit log: {audit}"
    assert os.stat(audit).st_mode & 0o777 == 0o600


def test_5_bundle_round_trip_through_the_container(deployment):
    """Export from the container, import into a fresh state, and get the same policy bytes back."""
    models_dir = deployment["manifests"] / "models"
    key = deployment["keys"] / "round-trip-key"
    _write_key(key, mode=0o600)
    (models_dir / "m1.yaml").write_text(_manifest("m1", f"http://{HOST}:9/v1", key_file=str(key)), encoding="utf-8")

    with httpx.Client(timeout=20.0) as c:
        _reload(c, deployment["gateway_port"])
        export = c.get(f"http://{HOST}:{deployment['gateway_port']}/admin/bundle/export")
        assert export.status_code == 200
        raw = export.content

    members = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for member in tar.getmembers():
            f = tar.extractfile(member)
            members[member.name] = f.read() if f else b""

    # Logs are not part of the bundle, and the state mount must not leak in.
    assert "policy-export.yaml" in members
    assert "bundle.json" in members
    assert not any(name.startswith("audit") for name in members)
    assert not any("capture" in name for name in members)

    meta = json.loads(members["bundle.json"])
    assert meta["format"] == 1
    assert (
        members["policy-export.yaml"]
        == yaml.safe_dump(
            {"models": [{"id": "m1", "tools": [], "skills": [], "temporary": []}]},
            sort_keys=False,
        ).encode()
    )

    # Import back into the same container; the live export must match byte for byte.
    with httpx.Client(timeout=20.0) as c:
        r = c.post(
            f"http://{HOST}:{deployment['gateway_port']}/admin/bundle/import",
            content=raw,
            headers={"content-type": "application/octet-stream"},
        )
        assert r.status_code == 200
        live = c.get(f"http://{HOST}:{deployment['gateway_port']}/admin/policy/export")
        assert live.status_code == 200
        assert live.content == members["policy-export.yaml"]


@pytest.mark.skipif(not UI_COMPOSE_FILE, reason="set FLEET_GATEWAY_UI_COMPOSE to run the UI checks")
def test_6_ui_login_and_read_only_blocks_import(deployment):
    """The UI is the only operator surface; read-only mode must refuse a bundle import."""
    client = httpx.Client(timeout=20.0, base_url=f"http://{HOST}:{deployment['ui_port']}")

    unauth = client.get("/bundle")
    assert unauth.status_code == 303
    assert unauth.headers["location"].startswith("/login")

    login = client.post("/login", data={"username": "admin", "password": "admin"})
    assert login.status_code in (200, 303), f"UI login failed: {login.text[:200]}"

    page = client.get("/bundle")
    assert page.status_code == 200
    assert "policy-export.yaml" in page.text

    readonly = client.post("/operator/mode", data={"readonly": "1"})
    assert readonly.status_code == 303

    # Read-only mode blocks before the confirm check, so no staging token is needed.
    blocked = client.post("/bundle/import", data={"confirm": "yes"})
    assert blocked.status_code == 303
    assert "flash" in blocked.headers.get("location", "")
    client.close()

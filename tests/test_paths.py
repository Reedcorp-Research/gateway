"""State-directory resolution must not follow a later working directory."""

import sqlite3
from pathlib import Path

from fleet_gateway.paths import resolve_runtime_paths


def test_state_dir_copy_once(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "old"
    state = tmp_path / "state"
    cwd.mkdir()
    (cwd / ".fleet-gateway-audit.jsonl").write_text('{"model":"m1"}\n', encoding="utf-8")
    (cwd / ".fleet-gateway-audit-20261125.jsonl").write_text("{}\n", encoding="utf-8")
    _write_catalog(cwd / "catalog.sqlite", 1)
    (cwd / ".fleet-gateway-capture.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.delenv("FLEET_GATEWAY_AUDIT", raising=False)
    monkeypatch.delenv("FLEET_GATEWAY_CATALOG", raising=False)
    monkeypatch.delenv("FLEET_GATEWAY_CAPTURE", raising=False)
    monkeypatch.delenv("FLEET_GATEWAY_LOG", raising=False)
    monkeypatch.setenv("FLEET_GATEWAY_STATE_DIR", str(state))
    first = resolve_runtime_paths(cwd)
    assert first["audit"].read_text(encoding="utf-8").startswith('{"model"')
    assert (state / "audit-20261125.jsonl").is_file()
    assert _count(first["catalog"]) == 1
    assert first["capture"].is_file()
    first["audit"].write_text("kept\n", encoding="utf-8")
    (cwd / ".fleet-gateway-audit.jsonl").write_text("newer\n", encoding="utf-8")
    second = resolve_runtime_paths(cwd)
    assert second["audit"].read_text(encoding="utf-8") == "kept\n"


def _write_catalog(path: Path, rows: int, *, checkpoint: bool = True) -> sqlite3.Connection | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute(
        "CREATE TABLE IF NOT EXISTS tools_catalog (name TEXT NOT NULL, name_norm TEXT NOT NULL UNIQUE)"
    )
    con.executemany(
        "INSERT INTO tools_catalog (name, name_norm) VALUES (?, ?)",
        [(f"tool-{i}", f"tool-{i}") for i in range(rows)],
    )
    con.commit()
    if checkpoint:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        return None
    return con


def _count(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM tools_catalog").fetchone()[0]
    finally:
        con.close()


def _env(monkeypatch, state: Path) -> None:
    monkeypatch.delenv("FLEET_GATEWAY_AUDIT", raising=False)
    monkeypatch.delenv("FLEET_GATEWAY_CATALOG", raising=False)
    monkeypatch.delenv("FLEET_GATEWAY_CAPTURE", raising=False)
    monkeypatch.delenv("FLEET_GATEWAY_LOG", raising=False)
    monkeypatch.setenv("FLEET_GATEWAY_STATE_DIR", str(state))


def test_catalog_backup_includes_uncheckpointed_wal(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "old"
    state = tmp_path / "state"
    held = _write_catalog(cwd / "catalog.sqlite", 2, checkpoint=False)
    assert held is not None
    held.execute("INSERT INTO tools_catalog (name, name_norm) VALUES ('late', 'late')")
    held.commit()
    assert Path(str(cwd / "catalog.sqlite") + "-shm").is_file()
    _env(monkeypatch, state)
    dest = resolve_runtime_paths(cwd)["catalog"]
    assert not Path(str(dest) + "-wal").exists()
    assert not Path(str(dest) + "-shm").exists()
    assert _count(dest) == 3
    checked = sqlite3.connect(f"file:{dest}?mode=ro", uri=True)
    try:
        assert checked.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        checked.close()
    held.close()


def test_valid_catalog_is_not_replaced(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "old"
    state = tmp_path / "state"
    _write_catalog(cwd / "catalog.sqlite", 1)
    _env(monkeypatch, state)
    dest = resolve_runtime_paths(cwd)["catalog"]
    (cwd / "catalog.sqlite").unlink()
    _write_catalog(cwd / "catalog.sqlite", 4)
    resolve_runtime_paths(cwd)
    assert _count(dest) == 1


def test_short_catalog_is_replaced_from_legacy(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "old"
    state = tmp_path / "state"
    _write_catalog(cwd / "catalog.sqlite", 2)
    _env(monkeypatch, state)
    dest = state / "catalog.sqlite"
    dest.parent.mkdir()
    _write_catalog(dest, 2)
    raw = bytearray(dest.read_bytes())
    raw[31] = raw[31] + 2
    dest.write_bytes(raw)
    resolve_runtime_paths(cwd)
    assert not Path(str(dest) + "-wal").exists()
    assert not Path(str(dest) + "-shm").exists()
    assert _count(dest) == 2
    checked = sqlite3.connect(f"file:{dest}?mode=ro", uri=True)
    try:
        assert checked.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        checked.close()


def test_missing_legacy_catalog_is_not_created(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "old"
    cwd.mkdir()
    state = tmp_path / "state"
    _env(monkeypatch, state)
    dest = resolve_runtime_paths(cwd)["catalog"]
    assert not dest.exists()


def test_locked_catalog_is_left_in_place(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "old"
    state = tmp_path / "state"
    _write_catalog(cwd / "catalog.sqlite", 3)
    _env(monkeypatch, state)
    dest = state / "catalog.sqlite"
    dest.parent.mkdir()
    _write_catalog(dest, 1)
    marker = dest.read_bytes()
    lock = sqlite3.connect(dest)
    lock.execute("BEGIN EXCLUSIVE")
    resolve_runtime_paths(cwd)
    assert dest.read_bytes() == marker
    lock.close()


def test_corrupt_catalog_is_not_rewritten(tmp_path: Path) -> None:
    from fleet_gateway.catalog import Catalog

    path = tmp_path / "catalog.sqlite"
    path.write_bytes(b"not a database" + b"\x00" * 200)
    before = path.stat().st_size
    catalog = Catalog(path)
    assert catalog.enabled is False
    assert path.stat().st_size == before


def test_supervisor_restarts_only_on_75(monkeypatch) -> None:
    import signal
    import subprocess

    from fleet_gateway.server import supervise

    previous = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)

    codes = [75, 0]
    started = {"n": 0}

    class Fake:
        def __init__(self, *_args, **_kwargs) -> None:
            started["n"] += 1

        def wait(self) -> int:
            return codes.pop(0)

        def poll(self):
            return None

        def terminate(self) -> None:
            return None

    monkeypatch.setattr(subprocess, "Popen", Fake)
    try:
        supervise()
    except SystemExit as exc:
        assert exc.code == 0
    assert started["n"] == 2

    started["n"] = 0
    codes[:] = [1]

    class Once(Fake):
        def wait(self) -> int:
            return 1

    monkeypatch.setattr(subprocess, "Popen", Once)
    try:
        supervise()
    except SystemExit as exc:
        assert exc.code == 1
    assert started["n"] == 1
    signal.signal(signal.SIGTERM, previous[0])
    signal.signal(signal.SIGINT, previous[1])

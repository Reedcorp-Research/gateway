"""Stable on-disk locations for gateway runtime files.

Audit, catalog, capture, and the operator log must not follow the process
working directory. Manifests stay where the operator points them.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
from pathlib import Path

LEGACY_AUDIT = ".fleet-gateway-audit.jsonl"
LEGACY_CAPTURE = ".fleet-gateway-capture.jsonl"
LEGACY_CATALOG = "catalog.sqlite"


def state_dir() -> Path:
    raw = os.environ.get("FLEET_GATEWAY_STATE_DIR")
    path = Path(raw) if raw else Path.home() / ".local/state/virtus/fleet-gateway"
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def resolve_runtime_paths(cwd: Path | None = None) -> dict[str, Path]:
    """Return absolute audit, catalog, capture, and log paths.

    Explicit environment variables win. Otherwise files live in the state
    directory. Audit and capture logs are copied once. The catalog is backed
    up through SQLite, never by copying the WAL or shared-memory files.
    Do not move the source catalog.
    """
    cwd = Path(cwd or Path.cwd())
    root = state_dir()
    audit = Path(os.environ["FLEET_GATEWAY_AUDIT"]) if os.environ.get("FLEET_GATEWAY_AUDIT") else root / "audit.jsonl"
    catalog = Path(os.environ["FLEET_GATEWAY_CATALOG"]) if os.environ.get("FLEET_GATEWAY_CATALOG") else audit.parent / "catalog.sqlite"
    capture_env = os.environ.get("FLEET_GATEWAY_CAPTURE")
    capture = Path(capture_env) if capture_env not in (None, "", "0", "1") else root / "capture.jsonl"
    log = Path(os.environ["FLEET_GATEWAY_LOG"]) if os.environ.get("FLEET_GATEWAY_LOG") else root / "gateway.log"
    if not os.environ.get("FLEET_GATEWAY_AUDIT"):
        _copy_if_absent(cwd / LEGACY_AUDIT, audit)
        _copy_rotated_audit(cwd, audit)
    if not os.environ.get("FLEET_GATEWAY_CATALOG"):
        _migrate_catalog(cwd / LEGACY_CATALOG, catalog)
    if capture_env in (None, "", "0", "1"):
        _copy_if_absent(cwd / LEGACY_CAPTURE, capture)
    for path in (audit.parent, catalog.parent, capture.parent, log.parent):
        path.mkdir(parents=True, exist_ok=True)
    return {"audit": audit, "catalog": catalog, "capture": capture, "log": log}


def _same_file(src: Path, dst: Path) -> bool:
    try:
        return src.resolve() == dst.resolve()
    except OSError:
        return False


def _catalog_status(path: Path) -> str:
    """Return missing, ok, locked, or bad. A lock is not corruption."""
    if not path.exists():
        return "missing"
    try:
        con = sqlite3.connect(path, timeout=0)
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            return "locked"
        return "bad"
    except sqlite3.Error:
        return "bad"
    try:
        con.execute("PRAGMA query_only=ON")
        rows = con.execute("PRAGMA integrity_check").fetchall()
        if len(rows) == 1 and rows[0][0] == "ok":
            return "ok"
        return "bad"
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            return "locked"
        return "bad"
    except sqlite3.Error:
        return "bad"
    finally:
        con.close()


def _table_counts(con: sqlite3.Connection) -> dict[str, int]:
    names = [
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {name: con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in names}


def _migrate_catalog(src: Path, dst: Path) -> None:
    """Back up the legacy catalog into dst. Never copy a WAL or shm file."""
    log = logging.getLogger("fleet_gateway")
    if _same_file(src, dst) or not src.is_file():
        return
    status = _catalog_status(dst)
    if status in {"ok", "locked"}:
        if status == "locked":
            log.warning("catalog migration skipped; destination is locked: %s", dst)
        return
    tmp = dst.with_name(dst.name + ".migrate")
    for extra in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        extra.unlink(missing_ok=True)
    src_con: sqlite3.Connection | None = None
    dst_con: sqlite3.Connection | None = None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src_con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        dst_con = sqlite3.connect(tmp)
        src_con.backup(dst_con)
        dst_con.commit()
        checked = dst_con.execute("PRAGMA integrity_check").fetchall()
        if checked != [("ok",)]:
            raise sqlite3.DatabaseError(f"integrity_check failed: {checked!r}")
        if _table_counts(src_con) != _table_counts(dst_con):
            raise sqlite3.DatabaseError("catalog backup row counts do not match the source")
        dst_con.close()
        dst_con = None
        src_con.close()
        src_con = None
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            log.warning("catalog migration skipped; database is locked: %s", exc)
        else:
            log.error("catalog migration failed: %s", exc)
        return
    except (sqlite3.Error, OSError) as exc:
        log.error("catalog migration failed: %s", exc)
        return
    finally:
        for con in (src_con, dst_con):
            if con is not None:
                con.close()
        for extra in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm"), Path(str(tmp) + "-journal")):
            extra.unlink(missing_ok=True)
    for extra in (Path(str(dst) + "-wal"), Path(str(dst) + "-shm")):
        extra.unlink(missing_ok=True)


def _copy_if_absent(src: Path, dst: Path) -> None:
    if dst.exists() or not src.is_file():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    try:
        dst.chmod(0o600)
    except OSError:
        pass


def _copy_rotated_audit(cwd: Path, audit: Path) -> None:
    """Copy ``.fleet-gateway-audit-YYYYMMDD.jsonl`` to ``audit-YYYYMMDD.jsonl``."""
    prefix = ".fleet-gateway-audit-"
    for src in cwd.glob(".fleet-gateway-audit-*.jsonl"):
        name = src.name
        if not name.startswith(prefix):
            continue
        dst = audit.parent / f"audit-{name[len(prefix):]}"
        _copy_if_absent(src, dst)

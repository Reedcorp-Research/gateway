"""Export and import a restorable gateway bundle.

The archive includes the exact ``GET /admin/policy/export`` document, the
manifest tree, bearer files, and a SQLite backup of the catalog. Logs are
not included.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .auth import read_bearer
from .catalog import Catalog
from .errors import GatewayError, bundle_rejected
from .manifests import LoadedManifests, ManifestLoader
from .state import RuntimeState

FORMAT = 1
MAX_MEMBER_BYTES = 32 * 1024 * 1024
ALLOWED_ROOT = {"bundle.json", "policy-export.yaml", "keys.json", "catalog.sqlite"}


def policy_export_text(loaded: LoadedManifests, now: datetime, restarted_at: datetime) -> str:
    """YAML body of ``GET /admin/policy/export`` at a frozen clock."""
    entries = []
    for mid, spec in sorted(loaded.models.items()):
        if loaded.primary_of.get(mid) != mid:
            continue
        eff = loaded.effective(spec, now, restarted_at)
        entries.append(
            {
                "id": mid,
                "tools": sorted(eff.tools),
                "skills": sorted(eff.skills),
                "temporary": eff.temporary,
            }
        )
    return yaml.safe_dump({"models": entries}, sort_keys=False)


def export_bytes(
    state: RuntimeState,
    catalog: Catalog,
    now: datetime,
    exported_at: datetime,
) -> bytes:
    loaded = state.current()
    policy = policy_export_text(loaded, now, state.restarted_at)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "policy-export.yaml").write_text(policy, encoding="utf-8")
        _copy_manifests(state.dir, root / "manifests")
        keys = _collect_keys(loaded, root / "keys")
        (root / "keys.json").write_text(json.dumps({"keys": keys}, indent=2) + "\n", encoding="utf-8")
        _export_catalog(catalog, root / "catalog.sqlite")
        members = _hash_members(root)
        meta = {
            "format": FORMAT,
            "exported_at": _iso(exported_at),
            "now": _iso(now),
            "restarted_at": _iso(state.restarted_at),
            "policy_version": state.policy_version,
            "sha256": members,
        }
        (root / "bundle.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return _tar_bytes(root)


def preview_bundle(raw: bytes, state: RuntimeState, catalog: Catalog) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        unpacked = _unpack(raw, Path(tmp))
        incoming, frozen_now, frozen_restart = _validate_unpacked(unpacked)
        return _diff(state.current(), incoming, catalog, unpacked)


def import_bundle(
    raw: bytes,
    state: RuntimeState,
    catalog: Catalog,
    path_map: dict[str, str] | None = None,
) -> None:
    path_map = path_map or {}
    with tempfile.TemporaryDirectory() as tmp:
        unpacked = _unpack(raw, Path(tmp))
        incoming, frozen_now, frozen_restart = _validate_unpacked(unpacked)
        rendered = policy_export_text(incoming, frozen_now, frozen_restart)
        bundled = (unpacked / "policy-export.yaml").read_text(encoding="utf-8")
        if rendered != bundled:
            raise bundle_rejected("policy-export.yaml does not match the manifests")
        keys = json.loads((unpacked / "keys.json").read_text(encoding="utf-8")).get("keys") or []
        # Snapshot all three before any change; a kill can land between steps.
        aside = Path(tmp) / "manifests-aside"
        shutil.copytree(state.dir, aside)
        catalog_bak = Path(tmp) / "catalog-aside.sqlite"
        catalog_missing = not (catalog.path and catalog.path.exists())
        saved_keys: list[tuple[Path, bytes | None, int | None]] = [
            (
                Path(path),
                Path(path).read_bytes() if Path(path).exists() else None,
                stat.S_IMODE(Path(path).stat().st_mode) if Path(path).exists() else None,
            )
            for item in keys
            for path in [item.get("path") or ""]
            if path
        ]
        loaded_ok = False
        try:
            _replace_tree(state.dir, unpacked / "manifests")
            try:
                state.load()
            except GatewayError:
                _replace_tree(state.dir, aside)
                state.load()
                raise
            loaded_ok = True
            _snapshot_catalog(catalog, catalog_bak, catalog_missing)
            try:
                _restore_catalog(catalog, unpacked / "catalog.sqlite")
            except (OSError, sqlite3.Error) as exc:
                _rollback(state, aside, catalog, catalog_bak, catalog_missing, saved_keys)
                raise bundle_rejected("catalog restore failed") from exc
            live = policy_export_text(state.current(), frozen_now, frozen_restart)
            if live != bundled:
                _rollback(state, aside, catalog, catalog_bak, catalog_missing, saved_keys)
                raise bundle_rejected("live policy export does not match policy-export.yaml")
            try:
                _apply_keys(keys, unpacked, path_map)
            except Exception:
                _rollback(state, aside, catalog, catalog_bak, catalog_missing, saved_keys)
                raise
        except GatewayError:
            if loaded_ok:
                _rollback(state, aside, catalog, catalog_bak, catalog_missing, saved_keys)
            raise
        except Exception:
            if loaded_ok:
                _rollback(state, aside, catalog, catalog_bak, catalog_missing, saved_keys)
            raise


def _validate_unpacked(unpacked: Path) -> tuple[LoadedManifests, datetime, datetime]:
    policy = unpacked / "policy-export.yaml"
    meta_path = unpacked / "bundle.json"
    if not policy.is_file() or not meta_path.is_file():
        raise bundle_rejected("bundle is missing policy-export.yaml")
    try:
        parsed = yaml.safe_load(policy.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise bundle_rejected("policy-export.yaml is not the policy export document") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("models"), list):
        raise bundle_rejected("policy-export.yaml is not the policy export document")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        frozen_now = _parse_iso(meta["now"])
        frozen_restart = _parse_iso(meta["restarted_at"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise bundle_rejected("bundle.json is missing the frozen clock") from exc
    try:
        incoming = ManifestLoader(unpacked / "manifests").load()
    except GatewayError as exc:
        raise bundle_rejected(exc.message) from exc
    # Export hashes the members before it writes bundle.json, so bundle.json itself
    # must be excluded from the comparison on import.
    actual = _hash_members(unpacked)
    actual.pop("bundle.json", None)
    expected = meta.get("sha256")
    if isinstance(expected, dict) and actual != expected:
        raise bundle_rejected("bundle member hashes do not match bundle.json")
    return incoming, frozen_now, frozen_restart


def _diff(current: LoadedManifests, incoming: LoadedManifests, catalog: Catalog, unpacked: Path) -> dict[str, Any]:
    current_ids = {mid for mid, primary in current.primary_of.items() if mid == primary}
    incoming_ids = {mid for mid, primary in incoming.primary_of.items() if mid == primary}
    changed = sorted(mid for mid in current_ids & incoming_ids if current.models[mid].as_object() != incoming.models[mid].as_object())
    keys = json.loads((unpacked / "keys.json").read_text(encoding="utf-8")).get("keys") or []
    key_rows = []
    for item in keys:
        path = item.get("path") or ""
        key_rows.append({"path": path, "action": "overwrite" if Path(path).exists() else "create"})
    policy = yaml.safe_load((unpacked / "policy-export.yaml").read_text(encoding="utf-8"))
    policy_ids = [row.get("id") for row in policy.get("models") or [] if isinstance(row, dict)]
    skill_count, tool_count = _catalog_counts(catalog)
    in_skills, in_tools = _count_sqlite(unpacked / "catalog.sqlite")
    return {
        "models_added": sorted(incoming_ids - current_ids),
        "models_removed": sorted(current_ids - incoming_ids),
        "models_changed": changed,
        "keys": key_rows,
        "catalog": {
            "skills": skill_count,
            "tools": tool_count,
            "incoming_skills": in_skills,
            "incoming_tools": in_tools,
        },
        "policy_models": policy_ids,
    }


def _collect_keys(loaded: LoadedManifests, dest: Path) -> list[dict[str, Any]]:
    dest.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[str]] = {}
    for mid, spec in sorted(loaded.models.items()):
        if loaded.primary_of.get(mid) != mid:
            continue
        for path in (spec.key_file, spec.upstream_key_file):
            if not path:
                continue
            grouped.setdefault(path, []).append(mid)
    rows = []
    used: set[str] = set()
    for index, (path, models) in enumerate(sorted(grouped.items())):
        try:
            read_bearer(path)
        except GatewayError as exc:
            raise bundle_rejected(f"key file refused: {path}") from exc
        base = Path(path).name
        archive = f"keys/{base}"
        if archive in used:
            archive = f"keys/{index}-{base}"
        used.add(archive)
        target = dest / Path(archive).name
        target.write_bytes(Path(path).read_bytes())
        rows.append(
            {
                "archive": archive,
                "path": path,
                "mode": "0600",
                "models": models,
            }
        )
    return rows


def _apply_keys(keys: list[dict[str, Any]], unpacked: Path, path_map: dict[str, str]) -> list[tuple[Path, bytes | None, int | None]]:
    if path_map:
        missing = [item.get("path") for item in keys if item.get("path") not in path_map]
        if missing:
            raise bundle_rejected("path_map does not cover every key")
    saved: list[tuple[Path, bytes | None, int | None]] = []
    try:
        for item in keys:
            original = str(item.get("path") or "")
            dest = Path(path_map.get(original, original))
            if not dest.is_absolute() or ".." in dest.parts:
                raise bundle_rejected("key destination must be an absolute path")
            archive = str(item.get("archive") or "")
            src = unpacked / archive
            if not src.is_file():
                raise bundle_rejected("bundle is missing a key file")
            prev = dest.read_bytes() if dest.exists() else None
            mode = stat.S_IMODE(dest.stat().st_mode) if dest.exists() else None
            saved.append((dest, prev, mode))
            _write_key(dest, src.read_bytes())
    except Exception:
        _restore_keys(saved)
        raise
    return saved


def _restore_keys(saved: list[tuple[Path, bytes | None, int | None]]) -> None:
    for dest, prev, mode in reversed(saved):
        if prev is None:
            dest.unlink(missing_ok=True)
            continue
        _write_key(dest, prev)
        if mode is not None:
            os.chmod(dest, mode)


def _write_key(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".key-")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        os.chmod(dest, 0o600)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _copy_manifests(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith("."):
            continue
        rel = path.relative_to(src)
        if any(part.startswith(".") for part in rel.parts):
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def _replace_tree(dest: Path, src: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for child in list(dest.iterdir()):
        if child.name.startswith("."):
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    if not src.exists():
        return
    for path in src.rglob("*"):
        rel = path.relative_to(src)
        target = dest / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def _rollback(
    state: RuntimeState,
    aside: Path,
    catalog: Catalog,
    catalog_bak: Path,
    catalog_missing: bool,
    saved_keys: list[tuple[Path, bytes | None, int | None]] | None = None,
) -> None:
    if saved_keys:
        _restore_keys(saved_keys)
    _replace_tree(state.dir, aside)
    if catalog_missing:
        catalog.close()
        if catalog.path is not None:
            catalog.path.unlink(missing_ok=True)
        catalog._open()
    else:
        _restore_catalog(catalog, catalog_bak)
    state.load()


def _export_catalog(catalog: Catalog, dest: Path) -> None:
    if catalog.path is not None and catalog.path.exists():
        _checkpoint(catalog.path)
        sqlite_backup(catalog.path, dest)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(dest)
    con.close()


def _checkpoint(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA wal_checkpoint(FULL)")
    finally:
        con.close()


def _snapshot_catalog(catalog: Catalog, dest: Path, missing: bool) -> None:
    if missing or catalog.path is None or not catalog.path.exists():
        dest.write_bytes(b"")
        return
    sqlite_backup(catalog.path, dest)


def _restore_catalog(catalog: Catalog, src: Path) -> None:
    if catalog.path is None:
        raise bundle_rejected("catalog path is not set")
    catalog.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(catalog.path) + suffix)
        sidecar.unlink(missing_ok=True)
    sqlite_backup(src, catalog.path)
    os.chmod(catalog.path, 0o600)
    catalog._open()


def sqlite_backup(src: Path, dst: Path) -> None:
    src_con = sqlite3.connect(src)
    try:
        _backup_connection(src_con, dst)
    finally:
        src_con.close()


def _backup_connection(src_con: sqlite3.Connection, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    dst_con = sqlite3.connect(dst)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()


def _catalog_counts(catalog: Catalog) -> tuple[int, int]:
    if catalog.path is None or not catalog.path.exists():
        return 0, 0
    return _count_sqlite(catalog.path)


def _count_sqlite(path: Path) -> tuple[int, int]:
    if not path.exists() or path.stat().st_size == 0:
        return 0, 0
    con = sqlite3.connect(path)
    try:
        skills = _table_count(con, "skills_catalog")
        tools = _table_count(con, "tools_catalog")
        return skills, tools
    finally:
        con.close()


def _table_count(con: sqlite3.Connection, table: str) -> int:
    found = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if not found:
        return 0
    row = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def _unpack(raw: bytes, dest: Path) -> Path:
    try:
        tar = tarfile.open(fileobj=io.BytesIO(raw), mode="r:")
    except tarfile.TarError as exc:
        raise bundle_rejected("bundle is not a tar archive") from exc
    with tar:
        for member in tar.getmembers():
            if not _allowed(member.name) or not member.isfile():
                raise bundle_rejected("bundle contains a refused member")
            target = dest / member.name
            if not _within(dest, target):
                raise bundle_rejected("bundle contains a refused member")
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.size > MAX_MEMBER_BYTES:
                raise bundle_rejected("bundle member is too large")
            extracted = tar.extractfile(member)
            if extracted is None:
                raise bundle_rejected("bundle contains a refused member")
            target.write_bytes(extracted.read())
    return dest


def _allowed(name: str) -> bool:
    if not name or name.startswith("/") or name.startswith("\\"):
        return False
    parts = Path(name).parts
    if ".." in parts or any(part.startswith(".") for part in parts):
        return False
    if name in ALLOWED_ROOT:
        return True
    return name.startswith("manifests/") or name.startswith("keys/")


def _within(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _hash_members(root: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _tar_bytes(root: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tar:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                tar.add(path, arcname=path.relative_to(root).as_posix())
    return buf.getvalue()


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("missing timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

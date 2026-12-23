"""Catalog store for payload remediation.

Implements docs/virtus-ide-tool-gateway-payload-remediation-database-schema.md.

Persists names the gateway has seen so an admin UI can populate allow-list
dropdowns. The catalog is not the allow-list and is not required to serve
traffic. Stripping uses the manifest snapshot already loaded for the model.

No I/O in the chat path beyond the SQLite upsert; upsert is best-effort and
never blocks forwarding.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .identity import (
    NULL_SCHEMA_HASH,
    AliasRegistry,
    bare_id,
    prefix_variant,
)

MAX_SAMPLE_BLOCK_BYTES = 8 * 1024


def _skill_norm(name: str) -> str:
    return unicodedata.normalize("NFC", name).strip().lower()


def _catalog_writable(path: Path) -> bool:
    """False when the file is corrupt or locked. Do not write in either case."""
    try:
        con = sqlite3.connect(path, timeout=0)
    except sqlite3.Error as exc:
        logging.getLogger("fleet_gateway").error("catalog not opened: %s", exc)
        return False
    try:
        con.execute("PRAGMA query_only=ON")
        rows = con.execute("PRAGMA integrity_check").fetchall()
        if rows == [("ok",)]:
            return True
        logging.getLogger("fleet_gateway").error("catalog integrity check failed: %s", rows)
        return False
    except sqlite3.Error as exc:
        logging.getLogger("fleet_gateway").error("catalog not opened: %s", exc)
        return False
    finally:
        con.close()


def _normalize(s: str) -> str:
    """Unicode NFC, trim, lower-case."""
    return unicodedata.normalize("NFC", s).strip().lower()


def _tool_row(r: tuple) -> dict:
    try:
        aliases = json.loads(r[5] or "[]")
    except json.JSONDecodeError:
        aliases = []
    return {
        "name": r[0],
        "origin": r[1],
        "schema_hash": r[2] or "",
        "last_seen": r[3],
        "hit_count": r[4],
        "aliases": aliases,
        "canonical_id": r[6],
    }


def _utcnow_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_stale(last_seen: str | None, stale_after_seconds: int | None) -> bool:
    """True when last_seen parses and is older than stale_after_seconds. Missing is not stale."""
    if stale_after_seconds is None or not last_seen:
        return False
    try:
        seen = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return (datetime.now(UTC) - seen).total_seconds() > stale_after_seconds


def _truncate_sample_block(block: str) -> str:
    """Cap sample_block at 8 KiB."""
    encoded = block.encode("utf-8")
    if len(encoded) <= MAX_SAMPLE_BLOCK_BYTES:
        return block
    truncated = encoded[:MAX_SAMPLE_BLOCK_BYTES].decode("utf-8", errors="ignore")
    return truncated


class Catalog:
    """SQLite-backed catalog of seen skills and tools."""

    def __init__(self, path: Path | None, audit_path: Path | None = None) -> None:
        self.path: Path | None = path
        self.enabled = False
        self.conn: sqlite3.Connection | None = None
        self.open_error: str | None = None
        self.registry = AliasRegistry()
        self._resolve_path(audit_path)
        self._open()

    def _resolve_path(self, audit_path: Path | None = None) -> None:
        if self.path is not None:
            return
        env = os.environ.get("FLEET_GATEWAY_CATALOG")
        if env:
            self.path = Path(env)
            return
        if audit_path is not None:
            self.path = audit_path.parent / "catalog.sqlite"
        else:
            self.path = Path("catalog.sqlite")

    def _open(self) -> None:
        if self.path is None:
            return
        if self.path.exists() and not _catalog_writable(self.path):
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.path), timeout=5.0)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=200")
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS skills_catalog (
                  id INTEGER PRIMARY KEY,
                  name TEXT NOT NULL,
                  name_norm TEXT NOT NULL UNIQUE,
                  description TEXT,
                  file_path TEXT,
                  sample_block TEXT,
                  last_seen TEXT NOT NULL,
                  hit_count INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS tools_catalog (
                  id INTEGER PRIMARY KEY,
                  name TEXT NOT NULL,
                  name_norm TEXT NOT NULL,
                  canonical_id TEXT NOT NULL UNIQUE,
                  description TEXT,
                  schema_hash TEXT,
                  origin TEXT NOT NULL,
                  aliases TEXT NOT NULL DEFAULT '[]',
                  last_seen TEXT NOT NULL,
                  hit_count INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_skills_last_seen ON skills_catalog(last_seen);
                CREATE INDEX IF NOT EXISTS idx_tools_last_seen ON tools_catalog(last_seen);
                CREATE INDEX IF NOT EXISTS idx_tools_name_norm ON tools_catalog(name_norm);
                """
            )
            if not self.path.exists():
                # File was just created; set restrictive mode.
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            self._migrate_tools()
            self.enabled = True
            self.open_error = None
        except sqlite3.Error as exc:
            self.conn = None
            self.enabled = False
            self.open_error = type(exc).__name__
            logging.getLogger("fleet_gateway").error("catalog open failed: %s", exc)

    def prune(self, older_than_days: int, keep_names: set[str]) -> None:
        if not self.enabled or self.conn is None:
            return
        from datetime import UTC, datetime, timedelta

        cutoff = (datetime.now(UTC) - timedelta(days=older_than_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        from .identity import canonical_tool_id

        keep = {name.strip() for name in keep_names if name and name.strip()}
        keep.update(canonical_tool_id(name) for name in keep_names if name)
        keep.update(_skill_norm(name) for name in keep_names if name)
        try:
            for table in ("skills_catalog", "tools_catalog"):
                rows = self.conn.execute(f"SELECT name, name_norm, last_seen FROM {table}").fetchall()
                for name, name_norm, last_seen in rows:
                    if (last_seen or "") >= cutoff:
                        continue
                    norm = _skill_norm(name or "")
                    if (name or "").strip() in keep or (name_norm or "") in keep or norm in keep:
                        continue
                    self.conn.execute(f"DELETE FROM {table} WHERE name_norm = ?", (name_norm,))
            self.conn.commit()
        except sqlite3.Error:
            return

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None
            self.enabled = False

    def upsert_skill(
        self,
        name: str,
        name_norm: str,
        description: str | None,
        file_path: str | None,
        sample_block: str,
    ) -> None:
        """Upsert a skill into the catalog. Never raises."""
        if not self.enabled or self.conn is None:
            return
        now = _utcnow_iso()
        sample = _truncate_sample_block(sample_block or "")
        try:
            self.conn.execute(
                """
                INSERT INTO skills_catalog
                  (name, name_norm, description, file_path, sample_block, last_seen, hit_count)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(name_norm) DO UPDATE SET
                  last_seen = excluded.last_seen,
                  hit_count = skills_catalog.hit_count + 1,
                  description = CASE
                    WHEN excluded.description IS NOT NULL AND excluded.description != ''
                         AND (skills_catalog.description IS NULL OR skills_catalog.description = '')
                    THEN excluded.description
                    ELSE skills_catalog.description
                  END,
                  file_path = CASE
                    WHEN excluded.file_path IS NOT NULL AND excluded.file_path != ''
                         AND (skills_catalog.file_path IS NULL OR skills_catalog.file_path = '')
                    THEN excluded.file_path
                    ELSE skills_catalog.file_path
                  END,
                  sample_block = CASE
                    WHEN excluded.sample_block IS NOT NULL AND excluded.sample_block != ''
                         AND (skills_catalog.sample_block IS NULL OR skills_catalog.sample_block = '')
                    THEN excluded.sample_block
                    ELSE skills_catalog.sample_block
                  END
                """,
                (name, name_norm, description, file_path, sample, now),
            )
            self.conn.commit()
        except sqlite3.Error:
            # Best-effort; do not block the chat path.
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass

    def _migrate_tools(self) -> None:
        """Collapse legacy (name_norm, schema_hash) rows onto one canonical id."""
        if self.conn is None:
            return
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(tools_catalog)").fetchall()]
        if "canonical_id" not in cols:
            rows = self.conn.execute("SELECT name, description, schema_hash, origin, last_seen, hit_count FROM tools_catalog").fetchall()
            self.conn.execute("ALTER TABLE tools_catalog RENAME TO tools_catalog_legacy")
            self.conn.execute(
                """
                CREATE TABLE tools_catalog (
                  id INTEGER PRIMARY KEY,
                  name TEXT NOT NULL,
                  name_norm TEXT NOT NULL,
                  canonical_id TEXT NOT NULL UNIQUE,
                  description TEXT,
                  schema_hash TEXT,
                  origin TEXT NOT NULL,
                  aliases TEXT NOT NULL DEFAULT '[]',
                  last_seen TEXT NOT NULL,
                  hit_count INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            grouped: dict[str, dict] = {}
            for name, description, schema_hash, origin, last_seen, hit_count in rows:
                cid = bare_id(name)
                slot = grouped.get(cid)
                digest = schema_hash or ""
                if digest == NULL_SCHEMA_HASH:
                    digest = ""
                if slot is None:
                    grouped[cid] = {
                        "name": name,
                        "description": description,
                        "schema_hash": digest or None,
                        "origin": origin,
                        "last_seen": last_seen,
                        "hit_count": hit_count or 0,
                        "aliases": [name],
                    }
                    continue
                slot["hit_count"] += hit_count or 0
                if (last_seen or "") >= (slot["last_seen"] or ""):
                    slot["last_seen"] = last_seen
                    slot["name"] = name
                    slot["origin"] = origin
                if description and not slot["description"]:
                    slot["description"] = description
                if digest and not slot["schema_hash"]:
                    slot["schema_hash"] = digest
                if name not in slot["aliases"]:
                    slot["aliases"].append(name)
            for cid, slot in grouped.items():
                self.conn.execute(
                    """
                    INSERT INTO tools_catalog
                      (name, name_norm, canonical_id, description, schema_hash, origin, aliases, last_seen, hit_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slot["name"],
                        cid,
                        cid,
                        slot["description"],
                        slot["schema_hash"],
                        slot["origin"],
                        json.dumps(slot["aliases"]),
                        slot["last_seen"],
                        slot["hit_count"],
                    ),
                )
            self.conn.execute("DROP TABLE tools_catalog_legacy")
            self.conn.commit()
        self._load_aliases()

    def _load_aliases(self) -> None:
        if self.conn is None:
            return
        for name, aliases, cid in self.conn.execute("SELECT name, aliases, canonical_id FROM tools_catalog"):
            self.registry.remember(name, cid)
            try:
                stored = json.loads(aliases or "[]")
            except json.JSONDecodeError:
                stored = []
            for alias in stored:
                self.registry.remember(alias, cid)

    def _fold_target(self, cid: str, description: str | None) -> str:
        if not description or self.conn is None:
            return cid
        rows = self.conn.execute(
            "SELECT canonical_id, description FROM tools_catalog WHERE description = ? AND canonical_id != ?",
            (description, cid),
        ).fetchall()
        matches = [row[0] for row in rows if prefix_variant(cid, row[0])]
        if len(matches) == 1:
            return matches[0]
        return cid

    def upsert_tool(
        self,
        name: str,
        name_norm: str,
        description: str | None,
        schema_hash: str,
        origin: str,
    ) -> None:
        """Upsert a tool into the catalog. Never raises.

        Identity is the canonical id, not the schema hash. A missing hash does not insert a second row.
        """
        if not self.enabled or self.conn is None:
            return
        now = _utcnow_iso()
        digest = schema_hash or ""
        if digest == NULL_SCHEMA_HASH:
            digest = ""
        try:
            cid = self._fold_target(self.registry.canonical(name) if name_norm == "" else bare_id(name), description)
            # Prefer the learned alias if this raw name was already folded.
            cid = self.registry.canonical(name) if self.registry.canonical(name) != bare_id(name) else cid
            self.registry.remember(name, cid)
            existing = self.conn.execute(
                "SELECT aliases, schema_hash FROM tools_catalog WHERE canonical_id = ?",
                (cid,),
            ).fetchone()
            aliases = [name]
            if existing is not None:
                try:
                    aliases = json.loads(existing[0] or "[]")
                except json.JSONDecodeError:
                    aliases = []
                if name not in aliases:
                    aliases.append(name)
            self.conn.execute(
                """
                INSERT INTO tools_catalog
                  (name, name_norm, canonical_id, description, schema_hash, origin, aliases, last_seen, hit_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(canonical_id) DO UPDATE SET
                  last_seen = excluded.last_seen,
                  hit_count = tools_catalog.hit_count + 1,
                  origin = excluded.origin,
                  aliases = excluded.aliases,
                  description = CASE
                    WHEN excluded.description IS NOT NULL AND excluded.description != ''
                         AND (tools_catalog.description IS NULL OR tools_catalog.description = '')
                    THEN excluded.description
                    ELSE tools_catalog.description
                  END,
                  schema_hash = CASE
                    WHEN excluded.schema_hash IS NOT NULL AND excluded.schema_hash != ''
                    THEN excluded.schema_hash
                    ELSE tools_catalog.schema_hash
                  END
                """,
                (
                    name,
                    cid,
                    cid,
                    description,
                    digest or None,
                    origin,
                    json.dumps(aliases),
                    now,
                ),
            )
            self.conn.commit()
        except sqlite3.Error:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass

    def upsert_items(self, items: list[Any]) -> None:
        """Best-effort catalog upsert. Never raises."""
        for item in items:
            origin = getattr(item, "origin", None)
            if origin is None and hasattr(item, "sample_block"):
                self.upsert_skill(
                    item.name,
                    item.name_norm,
                    item.description,
                    item.file_path,
                    item.sample_block,
                )
            elif origin is not None:
                self.upsert_tool(
                    item.name,
                    item.name_norm,
                    item.description,
                    item.schema_hash,
                    item.origin,
                )

    def list_skills(self) -> list[dict[str, Any]]:
        """Return all skills sorted by name_norm."""
        if not self.enabled or self.conn is None:
            return []
        try:
            rows = self.conn.execute("SELECT name, last_seen, hit_count FROM skills_catalog ORDER BY name_norm").fetchall()
            return [{"name": r[0], "last_seen": r[1], "hit_count": r[2]} for r in rows]
        except sqlite3.Error:
            return []

    def list_tools(self) -> list[dict[str, Any]]:
        """Return all tools sorted by name_norm."""
        if not self.enabled or self.conn is None:
            return []
        try:
            rows = self.conn.execute(
                "SELECT name, origin, schema_hash, last_seen, hit_count, aliases, canonical_id FROM tools_catalog ORDER BY canonical_id"
            ).fetchall()
            return [_tool_row(r) for r in rows]
        except sqlite3.Error:
            return []

    def status(self) -> str:
        """missing | ok | disabled. An absent file is missing unless open failed."""
        if self.path is None:
            return "missing"
        if self.enabled:
            return "ok"
        if self.open_error or self.path.exists():
            return "disabled"
        return "missing"

    def read_catalog(self, stale_after_seconds: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Read tools and skills on a connection opened in this thread.

        An empty result means the file is absent or has no rows. A SQLite
        failure propagates so the admin caller can report it.
        """
        if self.path is None or not self.path.exists():
            return [], []
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            tool_rows = conn.execute(
                "SELECT name, origin, schema_hash, last_seen, hit_count, aliases, canonical_id FROM tools_catalog ORDER BY canonical_id"
            ).fetchall()
            skill_rows = conn.execute("SELECT name, last_seen, hit_count FROM skills_catalog ORDER BY name_norm").fetchall()
        finally:
            conn.close()
        tools = [_tool_row(r) for r in tool_rows]
        for row in tools:
            row["stale"] = _is_stale(row.get("last_seen"), stale_after_seconds)
        skills = [{"name": r[0], "last_seen": r[1], "hit_count": r[2], "stale": _is_stale(r[1], stale_after_seconds)} for r in skill_rows]
        return tools, skills

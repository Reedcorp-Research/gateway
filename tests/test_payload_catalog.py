"""Catalog tests per the payload remediation test plan — SQLite upsert."""

import sqlite3
from pathlib import Path

import pytest

from fleet_gateway.catalog import Catalog


@pytest.fixture
def cat_path(tmp_path: Path) -> Path:
    return tmp_path / "catalog.sqlite"


def test_first_sight_inserts_skill_and_tool(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.upsert_skill("exa-search", "exa-search", "search", None, "<skill><name>exa-search</name></skill>")
    cat.upsert_tool("read_file", "read_file", "read a file", "", "tools_array")

    skills = cat.list_skills()
    tools = cat.list_tools()

    assert len(skills) == 1
    assert skills[0]["name"] == "exa-search"
    assert skills[0]["hit_count"] == 1
    assert skills[0]["last_seen"] is not None

    assert len(tools) == 1
    assert tools[0]["name"] == "read_file"
    assert tools[0]["origin"] == "tools_array"
    assert tools[0]["schema_hash"] == ""
    assert tools[0]["hit_count"] == 1


def test_second_sight_increments_hit_count(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.upsert_skill("exa-search", "exa-search", "search", None, "<skill>...</skill>")
    cat.upsert_skill("Exa-Search", "exa-search", "search", None, "<skill>...</skill>")

    skills = cat.list_skills()
    assert len(skills) == 1
    # name stays as first seen
    assert skills[0]["name"] == "exa-search"
    assert skills[0]["hit_count"] == 2


def test_tool_same_name_different_hash_stays_one_row(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.upsert_tool("read_file", "read_file", "read", "hash-a", "tools_array")
    cat.upsert_tool("read_file", "read_file", "read", "hash-b", "tools_array")

    tools = cat.list_tools()
    assert len(tools) == 1
    assert tools[0]["schema_hash"] == "hash-b"
    assert tools[0]["hit_count"] == 2


def test_tool_same_name_same_hash_increments(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.upsert_tool("read_file", "read_file", "read", "hash-a", "tools_array")
    cat.upsert_tool("read_file", "read_file", "read", "hash-a", "tools_array")

    tools = cat.list_tools()
    assert len(tools) == 1
    assert tools[0]["hit_count"] == 2
    assert tools[0]["origin"] == "tools_array"


def test_description_change_on_conflict(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.upsert_tool("read_file", "read_file", None, "hash-a", "tools_array")
    cat.upsert_tool("read_file", "read_file", "reads a file", "hash-a", "tools_array")

    tools = cat.list_tools()
    assert len(tools) == 1
    assert tools[0]["hit_count"] == 2


def test_read_catalog_from_another_thread(cat_path: Path) -> None:
    import threading

    cat = Catalog(cat_path)
    cat.upsert_tool("read_file", "read_file", None, "", "tools_array")
    cat.upsert_skill("exa-search", "exa-search", None, None, "<skill>...</skill>")
    found: list[tuple[list, list]] = []

    def run() -> None:
        found.append(cat.read_catalog())

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    tools, skills = found[0]
    assert [row["name"] for row in tools] == ["read_file"]
    assert [row["name"] for row in skills] == ["exa-search"]


def test_read_catalog_missing_file_is_empty(tmp_path: Path) -> None:
    cat = Catalog(tmp_path / "missing.sqlite")
    cat.path = tmp_path / "does-not-exist.sqlite"
    assert cat.read_catalog() == ([], [])


def test_catalog_disabled_returns_empty(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.enabled = False
    cat.conn = None

    cat.upsert_skill("x", "x", None, None, "<skill>...</skill>")
    cat.upsert_tool("y", "y", None, "", "tools_array")

    assert cat.list_skills() == []
    assert cat.list_tools() == []


def test_catalog_creates_file(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    cat = Catalog(db)
    assert db.exists()
    assert cat.enabled


def test_sort_by_name_norm(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    cat.upsert_skill("zebra", "zebra", None, None, "<skill>...</skill>")
    cat.upsert_skill("alpha", "alpha", None, None, "<skill>...</skill>")
    cat.upsert_skill("Mid", "mid", None, None, "<skill>...</skill>")

    skills = cat.list_skills()
    names = [s["name"] for s in skills]
    assert names == ["alpha", "Mid", "zebra"]


def test_sample_block_truncated_at_8kib(cat_path: Path) -> None:
    cat = Catalog(cat_path)
    big = "x" * (9 * 1024)
    sample = f"<skill><name>big</name><description>{big}</description></skill>"
    cat.upsert_skill("big", "big", None, None, sample)

    # Connect directly to verify stored length <= 8 KiB.
    conn = sqlite3.connect(cat_path)
    row = conn.execute("SELECT sample_block FROM skills_catalog").fetchone()
    conn.close()
    assert row is not None
    assert len(row[0].encode("utf-8")) <= 8 * 1024

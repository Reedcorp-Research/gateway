"""Shared fixtures for Fleet Gateway tests.

Sets the admin token file so every `/admin` route requires the bearer token
(item 55). Tests that call admin endpoints include the token in the
``Authorization: Bearer`` header.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _admin_token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point FLEET_GATEWAY_ADMIN_TOKEN_FILE at a temp file with a known token."""
    token_file = tmp_path / "admin-token"
    token_file.write_text("test-admin-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    monkey = os.environ.get("FLEET_GATEWAY_ADMIN_TOKEN_FILE")
    monkeypatch.setenv("FLEET_GATEWAY_ADMIN_TOKEN_FILE", str(token_file))
    yield
    if monkey is None:
        monkeypatch.delenv("FLEET_GATEWAY_ADMIN_TOKEN_FILE", raising=False)
    else:
        monkeypatch.setenv("FLEET_GATEWAY_ADMIN_TOKEN_FILE", monkey)


def admin_headers() -> dict[str, str]:
    """Headers carrying the admin bearer token for test requests."""
    return {"Authorization": "Bearer test-admin-token"}

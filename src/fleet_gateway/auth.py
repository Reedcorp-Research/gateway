"""Auth handler per functional specification §3.5 and schemas §1.1 (key_file, shared_key_group)."""

from __future__ import annotations

import hmac
from pathlib import Path

from .errors import upstream_auth_unavailable
from .manifests import ModelSpec


def normalize_bearer_line(line: str) -> str:
    """Canonical Authorization value. The file may be a raw token or already prefixed.

    Keklick and the Super-VL forwarder prepend ``Bearer `` themselves. A file that
    already contains the prefix is accepted once and is not doubled.
    """
    token = line.strip()
    if token.lower() == "bearer" or token.lower().startswith("bearer "):
        token = token[6:].strip()
    if not token or any(ch.isspace() for ch in token):
        raise upstream_auth_unavailable()
    return f"Bearer {token}"


def read_bearer(key_file: str) -> str:
    """Comparison file must be mode 0600 and a single token line (§3.5).

    The line is a raw token. A legacy ``Bearer `` prefix is stripped so existing
    files keep working. The returned value always starts with ``Bearer ``.
    """
    path = Path(key_file)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise upstream_auth_unavailable() from exc
    if stat_mode(path) != 0o600:
        raise upstream_auth_unavailable()
    lines = raw.splitlines()
    if len(lines) != 1 or not lines[0].strip():
        raise upstream_auth_unavailable()
    return normalize_bearer_line(lines[0])


def stat_mode(path: Path) -> int:
    import stat

    return stat.S_IMODE(path.stat().st_mode)


def normalize_bearer_header(authorization: str | None, model: str | None = None) -> str:
    """Canonical Authorization value. Requires a ``Bearer `` prefix.

    The token after the prefix is stripped of surrounding whitespace. Internal
    whitespace rejects the header. A missing prefix, including lowercase ``bearer``,
    is rejected. Returns ``Bearer {token}``.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise upstream_auth_unavailable(model)
    token = authorization[7:].strip()
    if not token or any(ch.isspace() for ch in token):
        raise upstream_auth_unavailable(model)
    return f"Bearer {token}"


def check_forwarded(spec: ModelSpec, authorization: str | None) -> str:
    """Forward the client bearer exactly as issued.

    Only a ``Bearer `` header is accepted. A token with internal whitespace is rejected.
    The value sent upstream is ``Bearer `` plus the token with surrounding whitespace removed.
    """
    return normalize_bearer_header(authorization, spec.id)


def check_issued_loopback(spec: ModelSpec, authorization: str | None) -> None:
    """Constant-time comparison against the comparison file; reread on every request."""
    if not spec.key_file:
        raise upstream_auth_unavailable(spec.id)
    expected = read_bearer(spec.key_file)
    given = normalize_bearer_header(authorization, spec.id)
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise upstream_auth_unavailable(spec.id)




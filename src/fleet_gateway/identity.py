"""Canonical tool identity for allow-list, catalog, and stream checks.

The wire name forwarded to the model is not rewritten. Decisions use the id.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

# SHA-256 of JSON null. The old collector stored this when parameters were missing.
NULL_SCHEMA_HASH = hashlib.sha256(b"null").hexdigest()

class AliasRegistry:
    """Per-catalog alias folds. Two gateway apps in one process must not share them."""

    def __init__(self) -> None:
        self._aliases: dict[str, str] = {}

    def remember(self, raw: str, canonical_id: str) -> None:
        """Map a raw wire name and its bare id onto a canonical id."""
        if not raw or not canonical_id:
            return
        self._aliases[raw] = canonical_id
        self._aliases[bare_id(raw)] = canonical_id
        self._aliases[canonical_id] = canonical_id

    def canonical(self, name: str) -> str:
        bare = bare_id(name)
        return self._aliases.get(name, self._aliases.get(bare, bare))


_CAMEL = re.compile(r"([a-z0-9])([A-Z])")


def bare_id(name: str) -> str:
    """NFC, trim, lower, split camelCase, collapse separators. No alias lookup."""
    text = unicodedata.normalize("NFC", name or "").strip()
    text = _CAMEL.sub(r"\1.\2", text).lower()
    text = re.sub(r"[^a-z0-9]+", ".", text).strip(".")
    return text


def canonical_tool_id(name: str, registry: AliasRegistry | None = None) -> str:
    """Bare id, then a learned alias if the catalog folded this spelling.

    The registry is the catalog's own when one is passed; otherwise matching stays
    the bare id. There is no module-global alias map: two gateway objects in one
    process must not share alias state.
    """
    bare = bare_id(name)
    if registry is None:
        return bare
    return registry._aliases.get(name, registry._aliases.get(bare, bare))


def known_schema_hash(params: object) -> str:
    """Hash a real parameters object. Missing or null is unknown, not an identity."""
    if params is None:
        return ""
    try:
        canonical = json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
    except (TypeError, ValueError):
        return ""
    digest = hashlib.sha256(canonical).hexdigest()
    if digest == NULL_SCHEMA_HASH:
        return ""
    return digest


def prefix_variant(left: str, right: str) -> bool:
    """True when two bare ids differ by one truncated or trailing-digit server token.

    The final function token must be equal. ``pylance.analyze`` and ``pylance.lsp``
    are not variants.
    """
    a = left.split(".")
    b = right.split(".")
    if len(a) < 2 or len(a) != len(b) or a[-1] != b[-1]:
        return False
    diffs = [i for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y]
    if len(diffs) != 1:
        return False
    x, y = a[diffs[0]], b[diffs[0]]
    if x.startswith(y) or y.startswith(x):
        return True
    return x.rstrip("0123456789") == y.rstrip("0123456789") and x != y


def allowed_ids(names: list[str] | set[str], registry: AliasRegistry | None = None) -> set[str]:
    return {canonical_tool_id(n, registry) for n in names if n}


def name_allowed(name: str, names: list[str] | set[str], registry: AliasRegistry | None = None) -> bool:
    return canonical_tool_id(name, registry) in allowed_ids(names, registry)

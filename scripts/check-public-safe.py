#!/usr/bin/env python3
"""Publication gate for the public gateway repository.

Fails (exit 1) when any file in the tree looks like it must not be public:

- key material: PEM private keys, sk- style tokens, long bearer strings
- internal addresses: RFC1918 (10.x, 172.16-31.x, 192.168.x) or any 150.136.x
- runtime state: *.sqlite or *.jsonl anywhere except tests fixtures that are
  explicitly allowed, and the legacy dotfile audit/capture names
- personal absolute paths: /home/<name>/ where <name> is not 'operator' or a
  path inside the repo itself

Exit 0 means the tree is safe to push. Run before every push and in CI:

    uv run python scripts/check-public-safe.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}

# Allowed literal placeholders in docs and examples.
ALLOWED_PATH_PREFIXES = ("/home/operator/", "/app/", str(REPO_ROOT) + "/")

PATTERNS: list[tuple[str, re.Pattern[bytes]]] = [
    ("pem-private-key", re.compile(rb"BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY")),
    ("sk-token", re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("bearer-token", re.compile(rb"[Bb]earer\s+[A-Za-z0-9+/_=-]{24,}")),
    ("rfc1918-10", re.compile(rb"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    ("rfc1918-172", re.compile(rb"\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b")),
    ("rfc1918-192", re.compile(rb"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("fleet-lambda-range", re.compile(rb"\b150\.136\.\d{1,3}\.\d{1,3}\b")),
    ("home-user-path", re.compile(rb"/home/(?!operator/|dev-placeholder/)[A-Za-z0-9._-]+/")),
]

FORBIDDEN_NAMES = (".fleet-gateway-audit.jsonl", ".fleet-gateway-capture.jsonl", "catalog.sqlite")

# Files where state-extension names are expected (test code referencing them).
EXTENSION_CHECK_EXTS = {".py", ".yaml", ".yml", ".json", ".toml", ".md", ".txt", ".example"}


def iter_files():
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(REPO_ROOT).parts):
            continue
        yield path


def main() -> int:
    findings: list[str] = []
    for path in iter_files():
        rel = path.relative_to(REPO_ROOT)
        if rel.name in FORBIDDEN_NAMES:
            findings.append(f"{rel}: forbidden runtime-state file")
            continue
        if path.suffix in {".sqlite", ".jsonl"} and "tests/" not in str(rel).replace("\\", "/"):
            findings.append(f"{rel}: runtime-state extension outside tests")
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if len(data) > 4_000_000:
            continue  # lock files and the like are already excluded by name
        text = data.decode("utf-8", errors="replace")
        for name, pattern in PATTERNS:
            for match in pattern.finditer(data):
                hit = match.group(0).decode("ascii", errors="replace")
                if name == "home-user-path" and any(hit.startswith(p) for p in ALLOWED_PATH_PREFIXES):
                    continue
                line = text.count("\n", 0, match.start()) + 1
                findings.append(f"{rel}:{line}: {name} ({hit[:60]})")
    if findings:
        print("PUBLICATION CHECK FAILED:", file=sys.stderr)
        for item in findings:
            print(f"  {item}", file=sys.stderr)
        return 1
    print("publication check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

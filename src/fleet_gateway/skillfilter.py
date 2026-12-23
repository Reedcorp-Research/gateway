"""Skill marker filter per functional specification §3.3 and schemas §1.4."""

from __future__ import annotations

import re
from datetime import datetime

from .manifests import LoadedManifests, ModelSpec

START = re.compile(r"<!-- skill:([a-zA-Z0-9_-]+) -->")
END = re.compile(r"<!-- /skill -->")


def filter_skills(loaded: LoadedManifests, spec: ModelSpec, messages: list[dict], now: datetime, restarted_at: datetime) -> tuple[list[dict], list[str], str]:
    """Scan system-role messages only. Returns (messages, removed skill ids, prompt_filter_mode).

    Malformed or unclosed markers are treated as unmarked text (passthrough).
    Markers outside system-role messages are left untouched.
    System content that is a list is walked part by part.
    """
    effective = loaded.effective(spec, now, restarted_at)
    removed: list[str] = []
    out: list[dict] = []
    blocks_seen_flag = False
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        if msg.get("role") != "system":
            out.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, str):
            blocks = _blocks(content)
            rebuilt = []
            for raw, name in blocks:
                if name is None:
                    rebuilt.append(raw)  # malformed marker: passthrough
                    continue
                blocks_seen_flag = True
                if name in effective.skills:
                    rebuilt.append(raw)
                else:
                    removed.append(name)
            out.append({**msg, "content": "".join(rebuilt)})
            continue
        if isinstance(content, list):
            new_parts: list[dict | str] = []
            for part in content:
                if isinstance(part, str):
                    text, saw = _apply_blocks(part, effective.skills, removed)
                    blocks_seen_flag = blocks_seen_flag or saw
                    new_parts.append(text)
                elif isinstance(part, dict) and part.get("type") in (None, "text") and isinstance(part.get("text"), str):
                    text, saw = _apply_blocks(part["text"], effective.skills, removed)
                    blocks_seen_flag = blocks_seen_flag or saw
                    new_parts.append({**part, "text": text})
                else:
                    new_parts.append(part)
            out.append({**msg, "content": new_parts})
            continue
        out.append(msg)
    return out, removed, ("marker" if blocks_seen_flag else "passthrough")


def _apply_blocks(content: str, allowed: list[str], removed: list[str]) -> tuple[str, bool]:
    """Return filtered text and whether a closed skill marker was seen."""
    rebuilt: list[str] = []
    saw = False
    for raw, name in _blocks(content):
        if name is None:
            rebuilt.append(raw)
            continue
        saw = True
        if name in allowed:
            rebuilt.append(raw)
        else:
            removed.append(name)
    return "".join(rebuilt), saw


def _blocks(content: str) -> list[tuple[str, str | None]]:
    """Split content into (segment, skill_name or None). Unclosed/malformed → name None."""
    segments: list[tuple[str, str | None]] = []
    pos = 0
    while pos < len(content):
        m = START.search(content, pos)
        if not m:
            segments.append((content[pos:], None))
            break
        segments.append((content[pos:m.start()], None))
        end = END.search(content, m.end())
        if not end:
            segments.append((content[m.start():], None))  # unclosed → passthrough
            break
        segments.append((content[m.start():end.end()], m.group(1)))
        pos = end.end()
    return segments




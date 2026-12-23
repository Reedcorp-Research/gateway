"""Insert persistent memory for qwen3.5-9b-exp only. Other models are unchanged."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

QWEN35_MODEL = "qwen3.5-9b-exp"
DEFAULT_PERSISTENT_URL = "http://127.0.0.1:8094"


def last_user_text(messages: list[dict[str, Any]] | None) -> str:
    for message in reversed(messages or []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("type") in (None, "text"):
                    parts.append(str(item.get("text") or ""))
            return "\n".join(part for part in parts if part).strip()
    return ""


def insert_memory(
    messages: list[dict[str, Any]], chunks: list[str]
) -> list[dict[str, Any]]:
    texts = [chunk.strip() for chunk in chunks if chunk and chunk.strip()]
    if not texts:
        return messages
    body = "\n".join(texts)
    note = "Relevant excerpts from long-term memory may appear below. Use them when pertinent; they are not exhaustive."
    memory = {"role": "system", "content": f"{note}\n<memory>\n{body}\n</memory>"}
    insert_at = 0
    while (
        insert_at < len(messages)
        and isinstance(messages[insert_at], dict)
        and messages[insert_at].get("role") == "system"
    ):
        insert_at += 1
    return messages[:insert_at] + [memory] + messages[insert_at:]


@dataclass
class MemoryInjection:
    messages: list[dict[str, Any]]
    query: str
    chunks: list[str]
    inserted: bool
    error: str | None = None


def _empty(messages: list[dict[str, Any]], query: str = "", error: str | None = None) -> MemoryInjection:
    return MemoryInjection(messages, query, [], False, error)


def _cap_memory(text: str) -> tuple[str, str | None]:
    raw = text.encode("utf-8")
    if len(raw) <= 8192:
        return text, None
    raw = raw[:8192]
    while raw and (raw[-1] & 0xC0) == 0x80:
        raw = raw[:-1]
    return raw.decode("utf-8"), "memory_truncated"


async def inject_qwen35_memory(
    model: str | None,
    messages: list[dict[str, Any]],
    memory_id: str | None = None,
) -> MemoryInjection:
    if memory_id != "qwen35" and model != QWEN35_MODEL:
        return _empty(messages)
    query = last_user_text(messages)
    if not query:
        return _empty(messages)
    url = (
        os.getenv("ECHO_PERSISTENT_URL", DEFAULT_PERSISTENT_URL).rstrip("/")
        + "/v1/retrieve"
    )
    headers: dict[str, str] = {}
    token = os.getenv("ECHO_ADMIN_TOKEN") or os.getenv("ECHO_PERSISTENT_TOKEN")
    if token:
        headers["X-Echo-Admin-Token"] = token
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            post_kwargs: dict[str, Any] = {"json": {"messages": [{"role": "user", "content": query}]}}
            if headers:
                post_kwargs["headers"] = headers
            response = await client.post(url, **post_kwargs)
        if response.status_code != 200:
            return _empty(messages, query, f"http_status_{response.status_code}")
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return _empty(messages, query, "retrieve_failed")
    chunks = [
        item.get("text")
        for item in (data.get("chunks") or [])
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]
    joined = "\n".join(chunk.strip() for chunk in chunks if chunk and chunk.strip())
    capped, cap_error = _cap_memory(joined)
    if cap_error:
        chunks = [capped] if capped.strip() else []
    updated = insert_memory(messages, chunks)
    kept = [chunk.strip() for chunk in chunks if chunk and chunk.strip()]
    inserted = bool(kept) and any(
        isinstance(message, dict)
        and message.get("role") == "system"
        and "<memory>" in str(message.get("content") or "")
        for message in updated
    )
    return MemoryInjection(updated, query, kept, inserted, cap_error)

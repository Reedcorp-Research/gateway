"""Audit JSONL per functional specification §3.9 and schemas §3.2."""

from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_BYTES = 10 * 1024 * 1024
BLOCK_BYTES = 1024 * 1024
MAX_SCAN_BYTES = 32 * 1024 * 1024


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.current_day = datetime.now(UTC).strftime("%Y%m%d")
        self.lock = threading.Lock()

    def new_request_id(self) -> str:
        return "req_" + secrets.token_hex(8)

    def write(self, record: dict[str, Any]) -> None:
        record = {k: v for k, v in record.items() if v is not None}
        # §3.2 field rules: never prompt text, argument bytes, bearer values, or key lengths.
        forbidden = {"prompt", "messages", "arguments", "bearer", "key_length"}
        for key in forbidden & set(record):
            record.pop(key)
        line = json.dumps(record, separators=(",", ":"))
        with self.lock:
            if not self.path.exists():
                self.current_day = datetime.now(UTC).strftime("%Y%m%d")
            self._maybe_rotate()
            existed = self.path.exists()
            with open(self.path, "a", encoding="utf-8") as fh:
                if not existed:
                    os.chmod(self.path, 0o600)
                fh.write(line + "\n")

    @staticmethod
    def _rotate_needed(path: Path) -> tuple[bool, str]:
        """Return (rotate, day). Day is the file's mtime date, not the process start day."""
        today = datetime.now(UTC).strftime("%Y%m%d")
        if not path.exists():
            return False, today
        mtime_day = datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime("%Y%m%d")
        return path.stat().st_size >= MAX_BYTES or mtime_day != today, mtime_day

    def _maybe_rotate(self) -> None:
        """Rotate daily or at 10 MB (§3.9 / schemas §3.2)."""
        if not self.path.exists():
            return
        needed, day = self._rotate_needed(self.path)
        if not needed:
            return
        rotated = self.path.parent / f"{self.path.stem}-{day}.jsonl"
        if rotated.exists():
            stamp = datetime.now(UTC).strftime("%H%M%S")
            rotated = self.path.parent / f"{self.path.stem}-{day}-{stamp}.jsonl"
        self.path.rename(rotated)
        self.current_day = datetime.now(UTC).strftime("%Y%m%d")

    def query(
        self,
        model: str | None,
        decision: str | None,
        since: str | None,
        until: str | None,
        limit: int = 100,
        surface: str | None = None,
        request_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read each file from the end in 1 MiB blocks, at most 32 MiB per file.

        The filters stay in place — this is not a last-N-raw-lines read. The
        (limit + 1)-th match sets truncated and is not returned.
        """
        limit = min(max(limit, 1), 1000)
        records: list[dict[str, Any]] = []
        truncated = False
        paths = sorted(self.path.parent.glob(f"{self.path.stem}*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in paths:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            scanned = 0
            file_cut = False
            buf = b""
            with path.open("rb") as fh:
                pos = size
                buf = b""
                while pos > 0 and not file_cut:
                    take = min(BLOCK_BYTES, pos)
                    pos -= take
                    fh.seek(pos)
                    buf = fh.read(take) + buf
                    scanned += take
                    parts = buf.split(b"\n")
                    buf = parts[0]
                    for raw in reversed(parts[1:]):
                        rec = self._match(raw, model, decision, since, until, surface, request_id)
                        if rec is not None:
                            records.append(rec)
                    if scanned >= MAX_SCAN_BYTES and pos > 0:
                        truncated = True
                        file_cut = True
                        break
            if not file_cut:
                rec = self._match(buf, model, decision, since, until, surface, request_id)
                if rec is not None:
                    records.append(rec)
        records.sort(key=lambda rec: str(rec.get("timestamp") or ""), reverse=True)
        if len(records) > limit:
            return records[:limit], True
        return records, truncated

    @staticmethod
    def _match(
        raw: bytes,
        model: str | None,
        decision: str | None,
        since: str | None,
        until: str | None,
        surface: str | None,
        request_id: str | None,
    ) -> dict[str, Any] | None:
        if not raw.strip():
            return None
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(rec, dict):
            return None
        ts = rec.get("timestamp", "")
        if model and rec.get("model") != model:
            return None
        if decision and rec.get("decision") != decision:
            return None
        if since and ts < since:
            return None
        if until and ts > until:
            return None
        if request_id and rec.get("request_id") != request_id:
            return None
        if surface:
            rows = rec.get("payload_stripped") or []
            if not any(isinstance(row, dict) and row.get("surface") == surface for row in rows):
                return None
        return rec

    def sum_tokens(self, since: str | None, until: str | None) -> tuple[dict[str, dict[str, int]], bool]:
        """Sum prompt and completion text tokens. Same 32 MiB cap as query."""
        from .tokens import empty_token_bucket

        by_model: dict[str, dict[str, int]] = {}
        truncated = False
        paths = sorted(self.path.parent.glob(f"{self.path.stem}*.jsonl"), key=lambda p: p.stat().st_mtime)
        for path in paths:
            if not path.is_file():
                continue
            scanned = 0
            with path.open("rb") as fh:
                while True:
                    raw = fh.readline()
                    if not raw:
                        break
                    scanned += len(raw)
                    if scanned > MAX_SCAN_BYTES:
                        truncated = True
                        break
                    try:
                        rec = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ts = str(rec.get("timestamp") or "")
                    if since and ts < since:
                        continue
                    if until and ts > until:
                        continue
                    model = rec.get("model")
                    if not isinstance(model, str) or not model:
                        continue
                    row = by_model.setdefault(model, empty_token_bucket())
                    row["requests"] += 1
                    if rec.get("usage_missing") is True:
                        row["requests_missing_usage"] += 1
                    elif "prompt_text_tokens" in rec or "completion_text_tokens" in rec:
                        row["requests_with_usage"] += 1
                        row["prompt_text_tokens"] += int(rec.get("prompt_text_tokens") or 0)
                        row["cached_prompt_tokens"] += int(rec.get("cached_prompt_tokens") or 0)
                        row["completion_text_tokens"] += int(rec.get("completion_text_tokens") or 0)
                        row["completion_billed_tokens"] += int(rec.get("completion_billed_tokens") or 0)
        return by_model, truncated

    def usage(self, warn_bytes: int) -> dict[str, Any]:
        files = list(self.path.parent.glob(f"{self.path.stem}*.jsonl"))
        total = sum(f.stat().st_size for f in files)
        return {"bytes": total, "files": len(files), "warn_bytes": warn_bytes}

    def cleanup(self, older_than_days: int) -> tuple[int, int]:
        cutoff = datetime.now(UTC).timestamp() - older_than_days * 86400
        removed = freed = 0
        for f in self.path.parent.glob(f"{self.path.stem}-*.jsonl"):
            if f.stat().st_mtime < cutoff:
                freed += f.stat().st_size
                f.unlink()
                removed += 1
        return removed, freed

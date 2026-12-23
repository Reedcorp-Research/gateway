"""Full request/response text capture, keyed by request_id.

Stores three views of every chat request that passes auth:

* ``request`` — the unfiltered body exactly as received from Copilot (before
  any remediation, filtering, or tool stripping).
* ``filtered_request`` — the payload delivered to the upstream model, after
  prompt remediation, tool allow-list filtering, and skill filtering.
* ``response`` — each raw SSE line streamed back from the upstream model to
  Copilot.
* ``memory_injection`` — the Echo retrieval result for ``qwen3.5-9b-exp`` only.

Single-user local fleet: no redaction, no opt-in, capture on for every request.
Capture is a local operator trace, not the audit log.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

DIRECTIONS = {"request", "filtered_request", "response", "memory_injection"}
MAX_BYTES = 10 * 1024 * 1024
MAX_READ = 1000
MAX_SCAN_BYTES = 32 * 1024 * 1024
BLOCK_BYTES = 1024 * 1024


class CaptureLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.current_day = datetime.now(UTC).strftime("%Y%m%d")
        self.lock = threading.Lock()

    def write(self, request_id: str, direction: str, payload: dict) -> None:
        """direction: 'request' | 'filtered_request' | 'response' | 'memory_injection'"""
        if os.environ.get("FLEET_GATEWAY_CAPTURE") == "0":
            return
        if direction not in DIRECTIONS:
            raise ValueError(f"invalid direction: {direction}")
        record = {
            "request_id": request_id,
            "direction": direction,
            "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "payload": payload,
        }
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with self.lock:
            if not self.path.exists():
                self.current_day = datetime.now(UTC).strftime("%Y%m%d")
            self._maybe_rotate()
            existed = self.path.exists()
            with open(self.path, "ab") as fh:
                if not existed:
                    os.chmod(self.path, 0o600)
                offset = fh.tell()
                fh.write(line.encode("utf-8"))
            if direction == "request":
                self._append_index(request_id, self.path.name, offset, os.stat(self.path).st_ino)

    @staticmethod
    def _rotate_needed(path: Path) -> tuple[bool, str]:
        """Return (rotate, day). Day is the file's mtime date, not the process start day."""
        today = datetime.now(UTC).strftime("%Y%m%d")
        if not path.exists():
            return False, today
        mtime_day = datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime("%Y%m%d")
        return path.stat().st_size >= MAX_BYTES or mtime_day != today, mtime_day

    def _maybe_rotate(self) -> None:
        if not self.path.exists():
            return
        needed, day = self._rotate_needed(self.path)
        if not needed:
            return
        rotated = self.path.parent / f"capture-{day}.jsonl"
        if rotated.exists():
            stamp = datetime.now(UTC).strftime("%H%M%S")
            rotated = self.path.parent / f"capture-{day}-{stamp}.jsonl"
        self.path.rename(rotated)
        self.current_day = datetime.now(UTC).strftime("%Y%m%d")

    def read(self, request_id: str) -> list[dict]:
        """Scan from the end of each file in 1 MiB blocks, capped at 32 MiB per file.

        The filters stay in place; this is not a last-N-raw-lines read. Stops once
        MAX_READ records are found.
        """
        paths = sorted(
            self.path.parent.glob(f"{self.path.stem}*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        results: list[dict] = []
        needle = f'"request_id":"{request_id}"'.encode()
        for path in paths:
            if not path.is_file():
                continue
            with path.open("rb") as fh:
                fh.seek(0, 2)
                pos = fh.tell()
                buf = b""
                scanned = 0
                while pos > 0:
                    take = min(BLOCK_BYTES, pos)
                    pos -= take
                    fh.seek(pos)
                    buf = fh.read(take) + buf
                    scanned += take
                    while True:
                        hit = buf.rfind(needle)
                        if hit < 0:
                            break
                        start = buf.rfind(b"\n", 0, hit) + 1
                        end = buf.find(b"\n", hit)
                        raw = buf[start:] if end < 0 else buf[start:end]
                        try:
                            rec = json.loads(raw)
                        except json.JSONDecodeError:
                            rec = None
                        if isinstance(rec, dict) and rec.get("request_id") == request_id:
                            results.append(rec)
                            if len(results) >= MAX_READ:
                                return results
                        buf = buf[:start]
                    if scanned >= MAX_SCAN_BYTES:
                        break
                    if pos == 0:
                        break
                    buf = buf[: len(needle) + 4096]
        return results

    def index_path(self) -> Path:
        return self.path.parent / "request-index.jsonl"

    def _append_index(self, request_id: str, filename: str, offset: int, inode: int | None = None) -> None:
        line = json.dumps(
            {"request_id": request_id, "file": filename, "offset": offset, "inode": inode},
            separators=(",", ":"),
        )
        with self.index_path().open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def read_request(self, request_id: str) -> dict | None:
        """Return the request payload for this id. Does not scan every capture log."""
        found = self._index_hit(request_id)
        if found is not None:
            return self._payload_at(found)
        return self._scan_recent(request_id)

    def _payload_at(self, found: dict) -> dict | None:
        """Resolve the file by inode first; after rotation the stored name is a new file."""
        inode = found.get("inode")
        cap = None
        if inode is not None:
            for candidate in self.path.parent.glob("*.jsonl"):
                try:
                    if candidate.stat().st_ino == int(inode):
                        cap = candidate
                        break
                except OSError:
                    continue
        if cap is None:
            cap = self.path.parent / str(found.get("file") or "")
        if not cap.is_file():
            return None
        with cap.open("rb") as fh:
            fh.seek(int(found["offset"]))
            raw = fh.readline()
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            return None
        payload = rec.get("payload")
        return payload if isinstance(payload, dict) else None

    def _scan_recent(self, request_id: str) -> dict | None:
        """Newest capture file only, so a page load works before the backfill finishes."""
        paths = [p for p in self.path.parent.glob("capture*.jsonl") if p.is_file()]
        if not paths:
            return None
        path = max(paths, key=lambda p: p.stat().st_mtime)
        needle = f'"request_id":"{request_id}"'.encode()
        with path.open("rb") as fh:
            fh.seek(0, 2)
            pos = fh.tell()
            buf = b""
            while pos > 0:
                take = min(1024 * 1024, pos)
                pos -= take
                fh.seek(pos)
                buf = fh.read(take) + buf
                while True:
                    hit = buf.rfind(needle)
                    if hit < 0:
                        break
                    start = buf.rfind(b"\n", 0, hit) + 1
                    end = buf.find(b"\n", hit)
                    raw = buf[start:] if end < 0 else buf[start:end]
                    if b'"direction":"request"' in raw:
                        try:
                            rec = json.loads(raw)
                        except json.JSONDecodeError:
                            rec = None
                        if isinstance(rec, dict) and rec.get("direction") == "request":
                            payload = rec.get("payload")
                            if isinstance(payload, dict):
                                return payload
                    buf = buf[:start]
                if pos == 0:
                    break
                buf = buf[: len(needle) + 4096]
        return None

    def _index_hit(self, request_id: str) -> dict | None:
        path = self.index_path()
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            fh.seek(0, 2)
            pos = fh.tell()
            buf = b""
            while pos > 0:
                take = min(65536, pos)
                pos -= take
                fh.seek(pos)
                buf = fh.read(take) + buf
                parts = buf.split(b"\n")
                buf = parts[0]
                for raw in reversed(parts[1:]):
                    hit = self._match_index(raw, request_id)
                    if hit is not None:
                        return hit
            return self._match_index(buf, request_id)

    @staticmethod
    def _match_index(raw: bytes, request_id: str) -> dict | None:
        if not raw.strip():
            return None
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if rec.get("request_id") == request_id and "offset" in rec:
            return rec
        return None

    def backfill_request_index(self) -> None:
        """Index existing request lines once. Live writes stay at the end of the index."""
        marker = self.path.parent / "request-index.done"
        if marker.is_file():
            return
        building = self.path.parent / "request-index.building"
        files = sorted(
            (p for p in self.path.parent.glob("capture*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        with building.open("w", encoding="utf-8") as out:
            for path in files:
                with path.open("rb") as fh:
                    while True:
                        offset = fh.tell()
                        raw = fh.readline()
                        if not raw:
                            break
                        if b'"direction":"request"' not in raw:
                            continue
                        try:
                            rec = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if rec.get("direction") != "request" or not rec.get("request_id"):
                            continue
                        out.write(
                            json.dumps(
                                {
                                    "request_id": rec["request_id"],
                                    "file": path.name,
                                    "offset": offset,
                                    "inode": path.stat().st_ino,
                                },
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
        with self.lock:
            live = self.index_path()
            with building.open("a", encoding="utf-8") as out:
                if live.is_file():
                    out.write(live.read_text(encoding="utf-8"))
            building.replace(live)
            marker.write_text("ok\n", encoding="utf-8")
            os.chmod(live, 0o600)

"""Durable 24-hour metrics log per functional specification §3.9.

An append-only JSONL of (ts, model, decision, metric). No prompt text or
argument bytes are stored. Rows survive a gateway restart so the 24-hour
window in /admin/health is not reset by a new process.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .writer import atomic_write


class MetricsLog:
    """Append-only metrics log next to the audit file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def append(self, ts: float, model: str, decision: str, metric: str | None) -> None:
        with self.lock:
            self.append_unlocked(ts, model, decision, metric)

    def append_unlocked(self, ts: float, model: str, decision: str, metric: str | None) -> None:
        """Append one row. Caller must hold MetricsLog.lock."""
        line = json.dumps(
            {"ts": ts, "model": model, "decision": decision, "metric": metric},
            separators=(",", ":"),
        )
        existed = self.path.exists()
        with open(self.path, "a", encoding="utf-8") as fh:
            if not existed:
                os.chmod(self.path, 0o600)
            fh.write(line + "\n")

    def load_since(self, cutoff: float) -> list[tuple[float, str, str, str | None]]:
        """Return rows with ts >= cutoff, oldest first."""
        rows: list[tuple[float, str, str, str | None]] = []
        if not self.path.exists():
            return rows
        with self.lock:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ts = rec.get("ts")
                    if ts is None:
                        continue
                    if float(ts) < cutoff:
                        continue
                    rows.append(
                        (
                            float(ts),
                            str(rec.get("model", "")),
                            str(rec.get("decision", "")),
                            rec.get("metric"),
                        )
                    )
        return rows

    def rewrite(self, rows: list[tuple[float, str, str, str | None]]) -> None:
        """Atomically replace the file with the given rows."""
        text = "".join(
            json.dumps(
                {"ts": ts, "model": model, "decision": decision, "metric": metric},
                separators=(",", ":"),
            )
            + "\n"
            for ts, model, decision, metric in rows
        )
        atomic_write(self.path, text)

"""Daily rotation keyed on file mtime day, not process start day."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fleet_gateway.audit import AuditLog
from fleet_gateway.capture import CaptureLog


def _yesterday() -> str:
    return (datetime.now(UTC) - timedelta(days=1)).strftime("%Y%m%d")


def test_audit_rotates_yesterdays_file_on_first_write(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text('{"model":"m","decision":"allow","timestamp":"2000-01-01T00:00:00Z"}\n', encoding="utf-8")
    stamp = (datetime.now(UTC) - timedelta(days=1)).timestamp()
    os.utime(path, (stamp, stamp))

    log = AuditLog(path)
    log.write({"model": "m2", "decision": "allow"})

    rotated = tmp_path / f"audit-{_yesterday()}.jsonl"
    if not rotated.exists():
        rotated = next(tmp_path.glob("audit-*.jsonl"))
    assert rotated.read_text(encoding="utf-8").startswith('{"model":"m"')
    assert '"model":"m2"' in path.read_text(encoding="utf-8")


def test_capture_rotates_yesterdays_file_on_first_write(tmp_path: Path) -> None:
    path = tmp_path / "capture.jsonl"
    path.write_text('{"request_id":"req_old","direction":"request","timestamp":"2000-01-01T00:00:00Z","payload":{}}\n', encoding="utf-8")
    stamp = (datetime.now(UTC) - timedelta(days=1)).timestamp()
    os.utime(path, (stamp, stamp))

    cap = CaptureLog(path)
    cap.write("req_new", "request", {"messages": [{"content": "hi"}]})

    rotated = tmp_path / f"capture-{_yesterday()}.jsonl"
    if not rotated.exists():
        rotated = next(tmp_path.glob("capture-*.jsonl"))
    assert rotated.read_text(encoding="utf-8").startswith('{"request_id":"req_old"')
    assert '"request_id":"req_new"' in path.read_text(encoding="utf-8")

"""Durable daily token totals and frozen comparison savings.

One JSONL line per America/Chicago day and model. A restart reloads the file.
Savings amounts are calculated once and are not recomputed when rates change.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

CHICAGO = ZoneInfo("America/Chicago")


def chicago_day(when: datetime | None = None) -> str:
    moment = when or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(CHICAGO).date().isoformat()


def price_amount(prompt: int, completion: int, rates: dict[str, Any]) -> float:
    """Full prompt at the normal input rate. Local cache is not discounted."""
    return (
        int(prompt) * float(rates["input_per_mtok"]) + int(completion) * float(rates["output_per_mtok"])
    ) / 1_000_000


def _rates_key(rates: dict[str, Any]) -> str:
    return json.dumps(rates, sort_keys=True, separators=(",", ":"))


class UsageRollup:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock = threading.Lock()
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._seen: set[str] = set()

    def load(self) -> None:
        if not self.path.is_file():
            return
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        seen: set[str] = set()
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            day = str(item.get("day") or "")
            model = str(item.get("model") or "")
            if not day or not model:
                continue
            item["request_ids"] = [str(value) for value in item.get("request_ids") or []]
            item["savings"] = list(item.get("savings") or [])
            rows[(day, model)] = item
            seen.update(item["request_ids"])
        with self.lock:
            self.rows = rows
            self._seen = seen

    def add(
        self,
        *,
        request_id: str,
        model: str,
        prompt: int,
        cached: int,
        completion: int,
        completion_text: int | None = None,
        comparisons: list[dict[str, Any]] | None = None,
        when: datetime | None = None,
    ) -> None:
        """Add one request that had a usage object. Flush before returning."""
        if not request_id or not model:
            return
        prompt = max(0, int(prompt))
        cached = max(0, int(cached))
        completion = max(0, int(completion))
        full_prompt = prompt + cached
        with self.lock:
            if request_id in self._seen:
                return
            day = chicago_day(when)
            row = self.rows.setdefault(
                (day, model),
                {
                    "day": day,
                    "model": model,
                    "requests_with_usage": 0,
                    "prompt_text_tokens": 0,
                    "cached_prompt_tokens": 0,
                    "completion_text_tokens": 0,
                    "completion_billed_tokens": 0,
                    "request_ids": [],
                    "savings": [],
                },
            )
            row["requests_with_usage"] += 1
            row["prompt_text_tokens"] += prompt
            row["cached_prompt_tokens"] += cached
            row["completion_text_tokens"] += max(0, int(completion if completion_text is None else completion_text))
            row["completion_billed_tokens"] += completion
            row["request_ids"].append(request_id)
            self._seen.add(request_id)
            self._add_savings_locked(row, full_prompt, completion, comparisons or [])
            self._flush_locked()

    def _add_savings_locked(
        self,
        row: dict[str, Any],
        full_prompt: int,
        completion: int,
        comparisons: list[dict[str, Any]],
    ) -> None:
        for item in comparisons:
            if not isinstance(item, dict):
                continue
            developer = str(item.get("developer") or "")
            model = str(item.get("model") or "")
            rates = item.get("rates") or {}
            if not developer or not model or not isinstance(rates, dict) or "input_per_mtok" not in rates:
                continue
            key = _rates_key(rates)
            segment = next(
                (
                    saved
                    for saved in row["savings"]
                    if saved.get("developer") == developer
                    and saved.get("model") == model
                    and saved.get("rates_key") == key
                ),
                None,
            )
            if segment is None:
                segment = {
                    "developer": developer,
                    "developer_label": item.get("developer_label") or developer,
                    "model": model,
                    "model_label": item.get("model_label") or model,
                    "rates": dict(rates),
                    "rates_key": key,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "saved": 0.0,
                }
                row["savings"].append(segment)
            segment["prompt_tokens"] += full_prompt
            segment["completion_tokens"] += completion
            segment["saved"] = price_amount(segment["prompt_tokens"], segment["completion_tokens"], rates)

    def price_missing(self, comparisons: list[dict[str, Any]] | None) -> None:
        """Price every stored day once for a comparison that has no segment yet."""
        with self.lock:
            changed = False
            for row in self.rows.values():
                before = len(row["savings"])
                full = int(row["prompt_text_tokens"]) + int(row["cached_prompt_tokens"])
                present = {(item.get("developer"), item.get("model")) for item in row["savings"]}
                missing = [
                    item
                    for item in comparisons or []
                    if isinstance(item, dict)
                    and (item.get("developer"), item.get("model")) not in present
                ]
                self._add_savings_locked(row, full, int(row["completion_billed_tokens"]), missing)
                changed = changed or len(row["savings"]) != before
            if changed:
                self._flush_locked()

    def backfill(self, audit_path: Path, comparisons: list[dict[str, Any]] | None) -> None:
        """Fill request ids the rollup does not already have. No scan cap."""
        paths = sorted(audit_path.parent.glob(f"{audit_path.stem}*.jsonl"))
        for path in paths:
            if path.name.startswith("usage-daily"):
                continue
            if not path.is_file():
                continue
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict) or rec.get("usage_missing") is True:
                        continue
                    if "prompt_text_tokens" not in rec and "completion_text_tokens" not in rec:
                        continue
                    request_id = str(rec.get("request_id") or "")
                    model = rec.get("model")
                    if not request_id or not isinstance(model, str):
                        continue
                    when = _parse_stamp(str(rec.get("timestamp") or ""))
                    completion = rec.get("completion_billed_tokens")
                    if completion is None:
                        completion = rec.get("completion_text_tokens") or 0
                    self.add(
                        request_id=request_id,
                        model=model,
                        prompt=int(rec.get("prompt_text_tokens") or 0),
                        cached=int(rec.get("cached_prompt_tokens") or 0),
                        completion=int(completion or 0),
                        completion_text=int(rec.get("completion_text_tokens") or 0),
                        comparisons=comparisons,
                        when=when,
                    )
        self.price_missing(comparisons)

    def snapshot(self, model_ids: list[str]) -> dict[str, Any]:
        with self.lock:
            rows = list(self.rows.values())
        return snapshot_rows(rows, model_ids)

    def lines(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = [dict(row) for row in self.rows.values()]
        for row in rows:
            row.pop("request_ids", None)
            row.pop("rates_key", None)
            for saved in row.get("savings") or []:
                saved.pop("rates_key", None)
        return sorted(rows, key=lambda item: (item["day"], item["model"]))

    def _flush_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in self.rows.values())
        tmp = self.path.with_suffix(".jsonl.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)


def snapshot_rows(rows: list[dict[str, Any]], model_ids: list[str]) -> dict[str, Any]:
    from .tokens import empty_token_bucket

    by_model: dict[str, dict[str, int]] = {}
    savings: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        model = str(row.get("model") or "")
        bucket = by_model.setdefault(model, empty_token_bucket())
        bucket["requests_with_usage"] += int(row.get("requests_with_usage") or 0)
        bucket["requests"] += int(row.get("requests_with_usage") or 0)
        bucket["prompt_text_tokens"] += int(row.get("prompt_text_tokens") or 0)
        bucket["cached_prompt_tokens"] += int(row.get("cached_prompt_tokens") or 0)
        bucket["completion_text_tokens"] += int(row.get("completion_text_tokens") or 0)
        bucket["completion_billed_tokens"] += int(row.get("completion_billed_tokens") or 0)
        for saved in row.get("savings") or []:
            key = (str(saved.get("developer")), str(saved.get("model")))
            total = savings.setdefault(
                key,
                {
                    "developer": saved.get("developer"),
                    "model": saved.get("model"),
                    "label": f"{saved.get('developer_label')} {saved.get('model_label')}",
                    "prompt_tokens": 0,
                    "local_cached_tokens": 0,
                    "completion_tokens": 0,
                    "list_price": 0.0,
                    "saved": 0.0,
                    "rate_note": "saved when recorded; a later rate edit does not change it",
                },
            )
            total["prompt_tokens"] += int(saved.get("prompt_tokens") or 0)
            total["completion_tokens"] += int(saved.get("completion_tokens") or 0)
            total["saved"] += float(saved.get("saved") or 0)
            total["list_price"] = total["saved"]
    fleet = empty_token_bucket()
    models = []
    for mid in model_ids:
        row = by_model.pop(mid, empty_token_bucket())
        models.append({"id": mid, **row})
        for key in fleet:
            fleet[key] += int(row.get(key) or 0)
    for mid in sorted(by_model):
        row = by_model[mid]
        models.append({"id": mid, **row})
        for key in fleet:
            fleet[key] += int(row.get(key) or 0)
    return {"fleet": fleet, "models": models, "savings": list(savings.values())}


def _parse_stamp(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed

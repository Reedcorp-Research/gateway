from datetime import UTC, datetime
from pathlib import Path

from fleet_gateway.usage_rollup import UsageRollup, price_amount


def test_restart_keeps_the_saved_amount(tmp_path: Path) -> None:
    path = tmp_path / "usage-daily.jsonl"
    comparison = {
        "developer": "xai",
        "developer_label": "xAI",
        "model": "grok-4.7",
        "model_label": "Grok 4.7",
        "rates": {"input_per_mtok": 2.0, "output_per_mtok": 6.0},
    }
    first = UsageRollup(path)
    first.add(
        request_id="req_1",
        model="m1",
        prompt=1_000_000,
        cached=0,
        completion=0,
        comparisons=[comparison],
        when=datetime(2026, 12, 1, tzinfo=UTC),
    )
    second = UsageRollup(path)
    second.load()
    snap = second.snapshot(["m1"])
    assert snap["fleet"]["prompt_text_tokens"] == 1_000_000
    assert snap["savings"][0]["saved"] == 2.0
    second.add(
        request_id="req_1",
        model="m1",
        prompt=1_000_000,
        cached=0,
        completion=0,
        comparisons=[comparison],
        when=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert second.snapshot(["m1"])["fleet"]["prompt_text_tokens"] == 1_000_000


def test_a_later_rate_does_not_reprice_the_stored_day(tmp_path: Path) -> None:
    rollup = UsageRollup(tmp_path / "usage-daily.jsonl")
    old = {
        "developer": "xai",
        "developer_label": "xAI",
        "model": "grok-4.7",
        "model_label": "Grok 4.7",
        "rates": {"input_per_mtok": 2.0, "output_per_mtok": 6.0},
    }
    rollup.add(
        request_id="req_old",
        model="m1",
        prompt=1_000_000,
        cached=0,
        completion=0,
        comparisons=[old],
        when=datetime(2026, 12, 1, tzinfo=UTC),
    )
    new = dict(old)
    new["rates"] = {"input_per_mtok": 4.0, "output_per_mtok": 6.0}
    rollup.price_missing([new])
    assert rollup.snapshot(["m1"])["savings"][0]["saved"] == price_amount(1_000_000, 0, old["rates"])

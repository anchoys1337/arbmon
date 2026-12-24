from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from arbmon.core.clock import FakeClock
from arbmon.recorder.capture import capture_fixture
from arbmon.recorder.recorder import RecordingSink, read_records, scrub


def _files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.jsonl.gz"))


async def test_on_change_mode_dedups(tmp_path: Path) -> None:
    sink = RecordingSink(tmp_path, FakeClock())
    assert await sink.record("gate", "currencies", {"a": 1}, mode="on_change")
    assert not await sink.record("gate", "currencies", {"a": 1}, mode="on_change")
    assert await sink.record("gate", "currencies", {"a": 2}, mode="on_change")
    records = list(read_records(_files(tmp_path)[0]))
    assert [r["payload"]["a"] for r in records] == [1, 2]
    assert records[0]["source"] == "gate" and records[0]["kind"] == "currencies"


async def test_sampled_mode_respects_interval(tmp_path: Path) -> None:
    clock = FakeClock()
    sink = RecordingSink(tmp_path, clock, sampled_every_s=300)
    assert await sink.record("mexc", "tickers", {"x": 1}, mode="sampled")
    clock.advance(299)
    assert not await sink.record("mexc", "tickers", {"x": 2}, mode="sampled")
    clock.advance(1)
    assert await sink.record("mexc", "tickers", {"x": 3}, mode="sampled")


async def test_disabled_sink_writes_nothing(tmp_path: Path) -> None:
    sink = RecordingSink(tmp_path, FakeClock(), enabled=False)
    assert not await sink.record("gate", "currencies", {"a": 1}, mode="always")
    assert _files(tmp_path) == []


def test_scrub_removes_balances_recursively() -> None:
    payload = [{"coin": "ONE", "free": "10", "locked": "1", "networkList": [{"free": "3", "x": 1}]}]
    assert scrub(payload) == [{"coin": "ONE", "networkList": [{"x": 1}]}]


def test_cleanup_removes_old_days(tmp_path: Path) -> None:
    clock = FakeClock(start=1_790_000_000.0)
    (tmp_path / "2026-09-01").mkdir()
    (tmp_path / "2026-09-20").mkdir()
    sink = RecordingSink(tmp_path, clock, retention_days=7)
    assert sink.cleanup() == 1
    assert not (tmp_path / "2026-09-01").exists()
    assert (tmp_path / "2026-09-20").exists()


class _FakeExchange:
    id = "gate"

    async def public_spot_get_currencies(self, params: dict[str, Any]) -> Any:
        return [{"currency": "ONE", "free": "5", "chains": []}]

    async def close(self) -> None:
        return None


async def test_capture_fixture_writes_scrubbed_json(tmp_path: Path) -> None:
    out = await capture_fixture("gate", {}, tmp_path, exchange_factory=lambda _i, _c: _FakeExchange())
    assert out == tmp_path / "gate_currencies.json"
    assert json.loads(out.read_text(encoding="utf-8")) == [{"currency": "ONE", "chains": []}]


async def test_always_mode_records_all(tmp_path: Path) -> None:
    sink = RecordingSink(tmp_path, FakeClock())
    assert await sink.record("gate", "currencies", {"a": 1}, mode="always")
    assert await sink.record("gate", "currencies", {"a": 1}, mode="always")
    records = list(read_records(_files(tmp_path)[0]))
    assert len(records) == 2
    assert [r["payload"]["a"] for r in records] == [1, 1]


async def test_day_rollover(tmp_path: Path) -> None:
    clock = FakeClock(start=datetime(2026, 9, 25, 23, 59, 59, tzinfo=UTC).timestamp())
    sink = RecordingSink(tmp_path, clock)
    assert await sink.record("gate", "currencies", {"i": 0}, mode="always")
    clock.advance(2)
    assert await sink.record("gate", "currencies", {"i": 1}, mode="always")

    _verify_day_rollover(tmp_path)


def _verify_day_rollover(tmp_path: Path) -> None:
    day_dirs = sorted([d for d in tmp_path.iterdir() if d.is_dir()])
    assert [d.name for d in day_dirs] == ["2026-09-25", "2026-09-26"]

    for day_dir in day_dirs:
        records = list(read_records(day_dir / "gate.jsonl.gz"))
        assert len(records) == 1


async def test_concurrent_appends_serialized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import arbmon.recorder.recorder as recorder_module

    state = {"concurrent": 0, "peak": 0, "lock": threading.Lock()}
    original_append_gz = recorder_module._append_gz

    def tracked_append_gz(path: Path, line: str) -> None:
        with state["lock"]:
            state["concurrent"] += 1
            state["peak"] = max(state["peak"], state["concurrent"])
        try:
            time.sleep(0.02)
            original_append_gz(path, line)
        finally:
            with state["lock"]:
                state["concurrent"] -= 1

    monkeypatch.setattr(recorder_module, "_append_gz", tracked_append_gz)

    sink = RecordingSink(tmp_path, FakeClock())
    results = await asyncio.gather(
        *[sink.record("gate", f"kind{i}", {"i": i}, mode="always") for i in range(8)]
    )

    assert all(results)
    assert state["peak"] == 1

    records = list(read_records(_files(tmp_path)[0]))
    assert len(records) == 8
    payloads = sorted([r["payload"]["i"] for r in records])
    assert payloads == list(range(8))


def test_scrub_removes_okx_withdrawal_and_deposit_quotas() -> None:
    # квоты вывода/депозита OKX привязаны к аккаунту и выдают историю выводов
    payload = {"code": "0", "data": [{
        "ccy": "USDT", "chain": "USDT-ERC20", "canDep": True, "canWd": True, "fee": "1",
        "wdQuota": "10000000", "usedWdQuota": "25000", "depQuotaFixed": "",
        "usedDepQuotaFixed": "", "depQuoteDailyLayer2": "", "minWd": "2",
    }]}
    assert scrub(payload) == {"code": "0", "data": [{
        "ccy": "USDT", "chain": "USDT-ERC20", "canDep": True, "canWd": True, "fee": "1",
        "minWd": "2",
    }]}


async def test_record_serializes_off_the_event_loop(tmp_path: Path) -> None:
    # снимок Binance весит несколько МБ: scrub + json + sha256 не должны занимать event loop
    seen: list[int] = []

    class Probe:
        def __str__(self) -> str:
            seen.append(threading.get_ident())
            return "probe"

    sink = RecordingSink(tmp_path, FakeClock())
    assert await sink.record("gate", "currencies", {"x": Probe()}, mode="on_change")
    assert seen and all(ident != threading.get_ident() for ident in seen)
    assert not await sink.record("gate", "currencies", {"x": Probe()}, mode="on_change")

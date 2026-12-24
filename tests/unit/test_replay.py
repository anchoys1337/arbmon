from __future__ import annotations

import asyncio
from pathlib import Path

from arbmon.core.clock import FakeClock
from arbmon.recorder.recorder import RecordingSink
from arbmon.recorder.replay import format_replay, replay_currencies
from tests.fakes import coin
from tests.helpers import ONE, USDT_ETH


async def test_replay_turns_a_recorded_flip_into_one_event(tmp_path: Path) -> None:
    clock = FakeClock()
    sink = RecordingSink(tmp_path, clock)
    closed = [coin("USDT", USDT_ETH), coin("ONE", ONE, dep=False)]
    opened = [coin("USDT", USDT_ETH), coin("ONE", ONE, dep=True)]
    await sink.record("binance", "currencies", closed, mode="on_change")
    clock.advance(600)
    await sink.record("binance", "currencies", closed, mode="on_change")  # без изменений: не записывается
    await sink.record("binance", "currencies", opened, mode="on_change")
    # rglob блокирует event loop (ASYNC240): выносим в поток, как RecordingSink._append_gz
    recorded = await asyncio.to_thread(lambda: next(tmp_path.rglob("binance.jsonl.gz")))
    events = replay_currencies(recorded)
    assert [(e.kind.value, e.currency_id, e.network_code) for e in events] == [
        ("DEPOSIT_OPENED", "ONE", "ETH")]
    assert "DEPOSIT_OPENED binance ONE ETH" in format_replay(events)

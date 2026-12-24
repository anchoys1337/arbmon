from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbmon.core.clock import FakeClock
from arbmon.core.models import EventKind, Listing, StatusEvent
from arbmon.recorder.recorder import RecordingSink
from arbmon.sources.cex.markets import listings_from_markets
from arbmon.sources.cex.pollers import MarketsRefresher, TickerPoller
from arbmon.storage.db import connect, migrate
from arbmon.storage.repositories import ListingRepo

MARKETS: dict[str, Any] = {
    "ONE/USDT": {"spot": True, "quote": "USDT", "baseId": "ONE", "taker": 0.001, "active": True},
    "1000SATS/USDT": {"spot": True, "quote": "USDT", "baseId": "1000SATS", "taker": None,
                      "active": None},
    "ONE/BTC": {"spot": True, "quote": "BTC", "baseId": "ONE", "taker": 0.001, "active": True},
    "ONE/USDT:USDT": {"spot": False, "quote": "USDT", "baseId": "ONE", "taker": 0.0005,
                      "active": True},
}


def test_listings_filter_units_and_defaults() -> None:
    out = listings_from_markets("binance", MARKETS, unit_overrides={}, first_seen={"ONE/USDT": 5.0},
                                now=100.0)
    assert set(out) == {"ONE/USDT", "1000SATS/USDT"}
    assert out["ONE/USDT"].first_seen_at == 5.0 and out["ONE/USDT"].taker_fee == Decimal("0.001")
    sats = out["1000SATS/USDT"]
    assert sats.unit_multiplier == 1000 and sats.taker_fee == Decimal("0.001") and sats.active
    overridden = listings_from_markets("binance", MARKETS, unit_overrides={"1000SATS": 1},
                                       first_seen={}, now=100.0)
    assert overridden["1000SATS/USDT"].unit_multiplier == 1


def test_unit_overrides_case_insensitive() -> None:
    markets = {
        "SATS/USDT": {"spot": True, "quote": "USDT", "baseId": "SATS", "taker": 0.001, "active": True},
    }
    out = listings_from_markets("binance", markets, unit_overrides={"sats": 1000}, first_seen={},
                                now=100.0)
    assert out["SATS/USDT"].unit_multiplier == 1000


def test_taker_fee_zero_and_missing() -> None:
    markets = {
        "ZERO/USDT": {"spot": True, "quote": "USDT", "baseId": "ZERO", "taker": 0.0, "active": True},
        "MISS/USDT": {"spot": True, "quote": "USDT", "baseId": "MISS", "active": True},
    }
    out = listings_from_markets("binance", markets, unit_overrides={}, first_seen={}, now=100.0)
    assert out["ZERO/USDT"].taker_fee == Decimal("0")
    assert out["MISS/USDT"].taker_fee == Decimal("0.001")


class FakeEx:
    id = "mexc"

    def __init__(self) -> None:
        self.tickers: dict[str, Any] = {"ONE/USDT": {"bid": 1.0, "ask": 1.1, "quoteVolume": 5e4}}
        self.markets: dict[str, Any] = {"ONE/USDT": MARKETS["ONE/USDT"]}

    async def fetch_tickers(self) -> dict[str, Any]:
        return self.tickers

    async def load_markets(self, reload: bool = False) -> dict[str, Any]:
        return self.markets


async def test_ticker_poller_reports_new_symbols(tmp_path: Path) -> None:
    clock = FakeClock()
    seen: list[set[str]] = []
    got: list[str] = []

    async def on_new(exchange: str, symbols: set[str]) -> None:
        seen.append(symbols)

    ex = FakeEx()
    poller = TickerPoller(ex, clock, RecordingSink(tmp_path, clock),
                          on_tickers=lambda e, t, now: got.append(e), on_new_symbols=on_new)
    await poller.poll_once()
    ex.tickers["NEW/USDT"] = {"bid": 2.0, "ask": 2.1, "quoteVolume": 1e3}
    await poller.poll_once()
    assert seen == [{"NEW/USDT"}] and got == ["mexc", "mexc"]


async def test_ticker_poller_applies_tickers_before_refresh_and_retries_after_failure(
    tmp_path: Path,
) -> None:
    # если MarketsRefresher.refresh() падает, тикеры этого опроса не должны теряться,
    # а новый символ должен считаться "новым" ещё раз на следующем опросе (а не молча забытым на 30 мин)
    clock = FakeClock()
    got: list[str] = []
    seen: list[set[str]] = []
    calls = 0

    async def on_new(exchange: str, symbols: set[str]) -> None:
        nonlocal calls
        calls += 1
        seen.append(symbols)
        if calls == 1:
            raise RuntimeError("refresh failed")

    ex = FakeEx()
    poller = TickerPoller(ex, clock, RecordingSink(tmp_path, clock),
                          on_tickers=lambda e, t, now: got.append(e), on_new_symbols=on_new)
    await poller.poll_once()  # базовый опрос: ONE/USDT уже известен, on_new не зовётся
    ex.tickers["NEW/USDT"] = {"bid": 2.0, "ask": 2.1, "quoteVolume": 1e3}

    with pytest.raises(RuntimeError, match="refresh failed"):
        await poller.poll_once()
    assert got == ["mexc", "mexc"]  # тикеры применились несмотря на сбой обновления листингов
    assert seen == [{"NEW/USDT"}]

    await poller.poll_once()  # NEW/USDT не был отмечен known — тот же символ считается новым снова
    assert seen == [{"NEW/USDT"}, {"NEW/USDT"}]
    assert got == ["mexc", "mexc", "mexc"]

    await poller.poll_once()  # на этот раз on_new не упал: символ отмечен known, повторно не всплывает
    assert seen == [{"NEW/USDT"}, {"NEW/USDT"}]
    assert got == ["mexc", "mexc", "mexc", "mexc"]


async def test_markets_refresher_emits_new_listing_after_baseline(tmp_path: Path) -> None:
    clock = FakeClock()
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    events: list[StatusEvent] = []
    listings: dict[str, dict[str, Listing]] = {}

    async def on_events(evs: list[StatusEvent]) -> None:
        events.extend(evs)

    ex = FakeEx()
    ref = MarketsRefresher(ex, clock, ListingRepo(db), {},
                           on_listings=lambda e, ls: listings.__setitem__(e, ls),
                           on_events=on_events)
    assert await ref.refresh() == []
    # рынки, что есть уже при самом первом обновлении, старые: 24-часовое исключение ликвидности на них не действует
    assert listings["mexc"]["ONE/USDT"].first_seen_at == 0.0
    ex.markets["NEW/USDT"] = {"spot": True, "quote": "USDT", "baseId": "NEW", "taker": 0.001,
                              "active": True}
    clock.advance(60)
    new_events = await ref.refresh()
    assert [(e.kind, e.detail) for e in new_events] == [(EventKind.NEW_LISTING, "NEW/USDT")]
    assert events == new_events
    assert listings["mexc"]["NEW/USDT"].first_seen_at == clock.now()
    await db.close()

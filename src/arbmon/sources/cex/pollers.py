from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

from arbmon.core.clock import Clock
from arbmon.core.models import EventKind, Listing, RawNetworkRow, StatusEvent
from arbmon.recorder.recorder import RecordingSink
from arbmon.sources.cex.client import fetch_currencies_raw
from arbmon.sources.cex.markets import listings_from_markets
from arbmon.sources.cex.parsers import parse_currencies_checked
from arbmon.sources.cex.wallet_status import WalletStatusTracker
from arbmon.storage.repositories import ListingRepo, NetworkStateRepo

_DAY_S = 86_400.0


async def restore_tracker(tracker: WalletStatusTracker, repo: NetworkStateRepo, now: float) -> None:
    confirmed, pending = await repo.load()
    flaps = await repo.load_flap_times(since=now - _DAY_S)
    tracker.load(confirmed, pending, flaps, await repo.load_unstable())


class WalletPoller:
    def __init__(
        self,
        ex: Any,
        tracker: WalletStatusTracker,
        repo: NetworkStateRepo,
        sink: RecordingSink,
        clock: Clock,
        *,
        on_events: Callable[[list[StatusEvent]], Awaitable[None]],
        on_rows: Callable[[str, list[RawNetworkRow]], None] | None = None,
        on_polled: Callable[[str, float], None] | None = None,
        on_parse_failed: Callable[[str], None] | None = None,
    ) -> None:
        self._ex = ex
        self._tracker = tracker
        self._repo = repo
        self._sink = sink
        self._clock = clock
        self._on_events = on_events
        self._on_rows = on_rows
        self._on_polled = on_polled
        self._on_parse_failed = on_parse_failed

    async def poll_once(self) -> list[StatusEvent]:
        exchange = self._ex.id
        raw = await fetch_currencies_raw(self._ex)
        await self._sink.record(exchange, "currencies", raw, mode="on_change")
        rows, failed_all = parse_currencies_checked(exchange, raw)
        if failed_all and self._on_parse_failed is not None:
            self._on_parse_failed(exchange)
        if self._on_rows is not None:
            self._on_rows(exchange, rows)
        events = self._tracker.apply(exchange, rows)
        now = self._clock.now()
        confirmed, pending = self._tracker.export(exchange)
        await self._repo.save_exchange(exchange, confirmed, pending, now)
        await self._repo.save_unstable(self._tracker.unstable(), now)
        if events:
            await self._repo.insert_events(events)
            await self._on_events(events)
        if self._on_polled is not None:
            self._on_polled(exchange, now)
        return events


class TickerPoller:
    def __init__(
        self,
        ex: Any,
        clock: Clock,
        sink: RecordingSink,
        *,
        on_tickers: Callable[[str, Mapping[str, Mapping[str, Any]], float], None],
        on_new_symbols: Callable[[str, set[str]], Awaitable[None]],
    ) -> None:
        self._ex = ex
        self._clock = clock
        self._sink = sink
        self._on_tickers = on_tickers
        self._on_new_symbols = on_new_symbols
        self._known: set[str] | None = None

    async def poll_once(self) -> None:
        tickers = await self._ex.fetch_tickers()
        now = self._clock.now()
        slim = {s: {k: t.get(k) for k in ("bid", "ask", "quoteVolume")} for s, t in tickers.items()}
        await self._sink.record(self._ex.id, "tickers", slim, mode="sampled")
        symbols = set(tickers)
        # цены применяем прежде похода за листингом нового символа: если он упадёт, этот опрос
        # всё равно не потеряется; known помечаем только после успеха, иначе
        # неудавшийся рефреш листингов молча забыл бы новый символ на markets_min (~30 мин)
        self._on_tickers(self._ex.id, tickers, now)
        if self._known is None:
            self._known = symbols
        else:
            new = symbols - self._known
            if new:
                await self._on_new_symbols(self._ex.id, new)
                self._known |= new


class MarketsRefresher:
    def __init__(
        self,
        ex: Any,
        clock: Clock,
        repo: ListingRepo,
        unit_overrides: Mapping[str, int],
        *,
        on_listings: Callable[[str, dict[str, Listing]], None],
        on_events: Callable[[list[StatusEvent]], Awaitable[None]],
    ) -> None:
        self._ex = ex
        self._clock = clock
        self._repo = repo
        self._unit_overrides = unit_overrides
        self._on_listings = on_listings
        self._on_events = on_events
        self._first_seen: dict[str, float] | None = None

    async def refresh(self) -> list[StatusEvent]:
        exchange = self._ex.id
        markets = await self._ex.load_markets(reload=True)
        now = self._clock.now()
        if self._first_seen is None:
            self._first_seen = await self._repo.load_first_seen(exchange)
        had_baseline = bool(self._first_seen)
        listings = listings_from_markets(
            exchange, markets, unit_overrides=self._unit_overrides,
            first_seen=self._first_seen, now=now,
        )
        new_symbols = sorted(s for s in listings if s not in self._first_seen)
        if new_symbols:
            # Рынки, существующие в самом первом обновлении, не являются новыми листингами: 0.0 сохраняет
            # 24-часовое исключение ликвидности только для реальных листингов.
            seen_at = now if had_baseline else 0.0
            fresh = {s: seen_at for s in new_symbols}
            await self._repo.save_first_seen(exchange, fresh)
            self._first_seen.update(fresh)
            if not had_baseline:
                listings = {s: replace(lst, first_seen_at=0.0) for s, lst in listings.items()}
        self._on_listings(exchange, listings)
        events = [
            StatusEvent(kind=EventKind.NEW_LISTING, exchange=exchange, at=now, detail=s)
            for s in new_symbols
        ] if had_baseline else []
        if events:
            await self._on_events(events)
        return events

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from arbmon.config import AppConfig
from arbmon.core.models import EdgeStatus, Listing, NetworkKey, RawNetworkRow, TopOfBook
from arbmon.core.vol import MidHistory
from arbmon.registry.network_map import NetworkAliasMap
from arbmon.sources.cex.parsers import to_decimal
from arbmon.sources.cex.wallet_status import WalletStatusTracker


class MarketState:
    def __init__(self, config: AppConfig, tracker: WalletStatusTracker) -> None:
        self.config = config
        self.tracker = tracker
        self.listings: dict[str, dict[str, Listing]] = {}
        self.tops: dict[tuple[str, str], TopOfBook] = {}
        self.mids: dict[tuple[str, str], MidHistory] = {}
        self.wallet_polled_at: dict[str, float] = {}
        self.alias_map = NetworkAliasMap({}, {}, {})
        self.quarantine: dict[str, str] = {}
        self._quarantine_until: dict[str, float] = {}
        self.enabled_chains = {c.id for c in config.chains}
        self.version = 0  # растёт при изменениях, способных повлиять на маршруты
        self._rows: dict[str, list[RawNetworkRow]] = {}

    def update_listings(self, exchange: str, listings: dict[str, Listing]) -> None:
        self.listings[exchange] = listings
        self.version += 1

    def update_rows(self, exchange: str, rows: list[RawNetworkRow]) -> None:
        if not rows:
            # пустой снимок — это сбой опроса, а не делистинг всего: карта алиасов сетей этой
            # биржи не должна пропасть вместе с маршрутами (трекер сам разберётся со статусами)
            return
        self._rows[exchange] = rows
        all_rows = [r for ex_rows in self._rows.values() for r in ex_rows]
        self.alias_map = NetworkAliasMap.derive(all_rows, self.config.network_alias_overrides)
        self.version += 1

    def mark_wallet_polled(self, exchange: str, now: float) -> None:
        self.wallet_polled_at[exchange] = now

    def update_tickers(
        self, exchange: str, tickers: Mapping[str, Mapping[str, Any]], now: float
    ) -> None:
        listings = self.listings.get(exchange, {})
        for symbol, t in tickers.items():
            if symbol not in listings:
                continue
            bid, ask = to_decimal(t.get("bid")), to_decimal(t.get("ask"))
            bid = bid if bid is not None and bid > 0 else None
            ask = ask if ask is not None and ask > 0 else None
            if bid is not None and ask is not None and bid > ask:
                bid = ask = None  # bid > ask — это битые данные биржи, а не возможность для арбитража
            tob = TopOfBook(exchange, symbol, bid, ask, to_decimal(t.get("quoteVolume")), now)
            self.tops[(exchange, symbol)] = tob
            mid = tob.mid
            if mid is not None:
                self.mids.setdefault((exchange, symbol), MidHistory()).add(now, mid)

    def edge_status(self, key: NetworkKey, direction: Literal["withdraw", "deposit"]) -> EdgeStatus:
        if self.tracker.is_unstable(key.exchange):
            return EdgeStatus.UNKNOWN
        state = self.tracker.state_for(key)
        if state is None:
            return EdgeStatus.UNKNOWN
        return state.withdraw if direction == "withdraw" else state.deposit

    def pending_blocks(self, key: NetworkKey, direction: Literal["withdraw", "deposit"]) -> bool:
        # закрытие, замеченное одним опросом, ещё не событие, но и алертить ребро как OPEN нельзя
        pending = self.tracker.pending_for(key)
        if pending is None:
            return False
        status = pending.withdraw if direction == "withdraw" else pending.deposit
        return status in (EdgeStatus.CLOSED, EdgeStatus.UNKNOWN)

    def sigma_1m_pct(self, exchange: str, symbol: str) -> float | None:
        history = self.mids.get((exchange, symbol))
        return history.sigma_1m_pct() if history is not None else None

    def quarantine_asset(self, asset_key: str, reason: str, until: float) -> bool:
        if asset_key in self.quarantine:
            return False
        self.quarantine[asset_key] = reason
        self._quarantine_until[asset_key] = until
        self.version += 1
        return True

    def release_expired_quarantine(self, now: float) -> list[str]:
        released = [key for key, until in self._quarantine_until.items() if until <= now]
        for key in released:
            del self.quarantine[key]
            del self._quarantine_until[key]
        return released  # без version += 1: набор маршрутов не меняется, меняется лишь видимость карантина

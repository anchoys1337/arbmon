from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog

from arbmon.core.clock import Clock
from arbmon.core.models import NetworkKey
from arbmon.engine.sizing import sell_value
from arbmon.engine.state import MarketState
from arbmon.engine.verifier import BookFetcher
from arbmon.sources.cex.orderbook import fetch_order_book
from arbmon.storage.repositories import AlertRepo

_GIVE_UP_S = 3600.0


class OutcomeLabeler:
    def __init__(
        self,
        repo: AlertRepo,
        state: MarketState,
        exchanges: Mapping[str, Any],
        clock: Clock,
        *,
        fetch_book: BookFetcher = fetch_order_book,
    ) -> None:
        self._repo = repo
        self._state = state
        self._exchanges = exchanges
        self._clock = clock
        self._fetch_book = fetch_book
        self._log = structlog.get_logger().bind(component="labeler")

    async def run_due(self) -> int:
        now = self._clock.now()
        done = 0
        for row in await self._repo.due_outcomes(now):
            which = "eta" if row.outcome_label is None else "2eta"
            due_at = row.sent_at + row.eta_s * (1 if which == "eta" else 2)
            try:
                book = await self._fetch_book(self._exchanges[row.sell_exchange], row.sell_symbol,
                                              self._clock)
                usd = sell_value(book.bids, row.tokens_received, row.sell_unit, row.sell_taker)
            except Exception:
                self._log.exception("labeler_book_failed", alert_id=row.alert_id)
                if now - due_at < _GIVE_UP_S:
                    continue  # повторим на следующем прогоне
                usd = None  # делистинг или биржа недоступна уже час: считаем промахом и прекращаем попытки
            net_pct = None if usd is None else (usd - row.cost_usd) / row.cost_usd * 100
            edges_ok = (
                self._state.edge_status(NetworkKey.parse(row.buy_key), "withdraw").usable
                and self._state.edge_status(NetworkKey.parse(row.sell_key), "deposit").usable
            )
            label = "✅" if net_pct is not None and net_pct > 0 and edges_ok else "❌"
            await self._repo.set_outcome(row.alert_id, row.route_key, which, net_pct,
                                         label if which == "eta" else None)
            done += 1
        return done

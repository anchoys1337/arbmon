from __future__ import annotations

from typing import Any

from arbmon.core.clock import Clock
from arbmon.core.models import Level, OrderBook
from arbmon.sources.cex.parsers import to_decimal

# HTX принимает только несколько значений depth; None позволяет ccxt использовать depth по умолчанию (полная глубина).
ORDERBOOK_LIMITS: dict[str, int | None] = {"htx": None}
DEFAULT_LIMIT = 100


def _levels(raw: Any) -> list[Level]:
    out: list[Level] = []
    for entry in raw or []:
        price, amount = to_decimal(entry[0]), to_decimal(entry[1])
        if price is None or amount is None or price <= 0 or amount <= 0:
            continue
        out.append((price, amount))
    return out


async def fetch_order_book(ex: Any, symbol: str, clock: Clock) -> OrderBook:
    limit = ORDERBOOK_LIMITS.get(ex.id, DEFAULT_LIMIT)
    raw = await ex.fetch_order_book(symbol, limit)
    bids = tuple(sorted(_levels(raw.get("bids")), key=lambda lv: lv[0], reverse=True))
    asks = tuple(sorted(_levels(raw.get("asks")), key=lambda lv: lv[0]))
    return OrderBook(ex.id, symbol, bids, asks, clock.now())

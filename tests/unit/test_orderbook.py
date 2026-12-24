from __future__ import annotations

from decimal import Decimal as D
from typing import Any

from arbmon.core.clock import FakeClock
from arbmon.sources.cex.orderbook import fetch_order_book


class FakeEx:
    id = "htx"

    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None]] = []

    async def fetch_order_book(self, symbol: str, limit: int | None = None) -> dict[str, Any]:
        self.calls.append((symbol, limit))
        return {"bids": [[1.0, 5], [1.1, 2], [0, 3]], "asks": [[1.3, 1], [1.2, 4], [1.25, -1]]}


async def test_fetch_order_book_sorts_and_cleans() -> None:
    ex = FakeEx()
    ob = await fetch_order_book(ex, "ONE/USDT", FakeClock())
    assert ex.calls == [("ONE/USDT", None)]  # htx: глубина по умолчанию exchange
    assert ob.bids == ((D("1.1"), D(2)), (D("1.0"), D(5)))
    assert ob.asks == ((D("1.2"), D(4)), (D("1.3"), D(1)))

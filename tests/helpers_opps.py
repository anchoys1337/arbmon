from __future__ import annotations

from decimal import Decimal
from typing import Any

from arbmon.core.models import EdgeStatus, NetworkKey, OrderBook
from arbmon.engine.routes import Route, Venue
from arbmon.engine.sizing import LegFees, SizePoint
from arbmon.engine.verifier import Opportunity
from tests.helpers import ONE, listing


def make_route(buy_ex: str, sell_ex: str, symbol: str = "ONE/USDT", base: str = "ONE",
               contract: str = ONE) -> Route:
    return Route(
        "ethereum", contract,
        Venue(listing(buy_ex, symbol, base), NetworkKey(buy_ex, base, "ETH")),
        Venue(listing(sell_ex, symbol, base), NetworkKey(sell_ex, base, "ETH")),
    )


def make_opportunity(buy_ex: str, sell_ex: str, net_pct: str, net_usd: str,
                     confidence: str = "HIGH", symbol: str = "ONE/USDT",
                     verified_at: float = float("inf")) -> Opportunity:
    # verified_at по умолчанию "всегда свежий": большинство golden-тестов не про устаревание
    # verified_at (Lifecycle._top) и продвигают clock независимо от него; передавай
    # verified_at=<now> явно там, где важна свежесть конкретной Opportunity.
    base = symbol.split("/")[0]
    point = SizePoint(Decimal(1000), Decimal(1000), Decimal(999), Decimal(999),
                      Decimal(1000) + Decimal(net_usd), Decimal(net_usd), Decimal(net_pct))
    fees = LegFees(Decimal("0.001"), Decimal("0.001"), Decimal(1), Decimal(0), None, None, None)
    return Opportunity(make_route(buy_ex, sell_ex, symbol, base), point, Decimal(3), 600.0,
                       confidence, Decimal(net_pct) + 1, False, EdgeStatus.OPEN, EdgeStatus.OPEN,
                       fees, True, verified_at)


class FakeBookSource:
    """Внедряемая замена для fetch_order_book."""

    def __init__(self, books: dict[tuple[str, str], OrderBook]) -> None:
        self.books = books
        self.calls = 0

    async def __call__(self, ex: Any, symbol: str, clock: Any) -> OrderBook:
        self.calls += 1
        return self.books[(ex.id, symbol)]

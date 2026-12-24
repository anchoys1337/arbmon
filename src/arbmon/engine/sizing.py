from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from arbmon.core.models import Level

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)


@dataclass(frozen=True, slots=True)
class LegFees:
    # withdraw_fixed/withdraw_min/withdraw_max/deposit_min — в токенах, не в единицах листинга (лотах кошелька)
    taker_buy: Decimal
    taker_sell: Decimal
    withdraw_fixed: Decimal
    withdraw_pct: Decimal
    withdraw_min: Decimal | None
    withdraw_max: Decimal | None
    deposit_min: Decimal | None


@dataclass(frozen=True, slots=True)
class SizePoint:
    cost_usd: Decimal
    tokens_gross: Decimal
    tokens_withdrawn: Decimal
    tokens_received: Decimal
    usd_out: Decimal
    net_usd: Decimal
    net_pct: Decimal


class _Side:
    """Префиксные суммы по уровням книги (уже в единицах токенов и порядке обхода)."""

    def __init__(self, levels: Sequence[Level]) -> None:
        self.prices = [p for p, _ in levels]
        self.cum_q: list[Decimal] = []
        self.cum_v: list[Decimal] = []
        q = v = _ZERO
        for price, qty in levels:
            q += qty
            v += price * qty
            self.cum_q.append(q)
            self.cum_v.append(v)
        self.total_q = q
        self.total_v = v

    def value(self, amount: Decimal) -> Decimal | None:
        if amount <= 0:
            return _ZERO
        if amount > self.total_q:
            return None
        i = bisect_left(self.cum_q, amount)
        prev_q = self.cum_q[i - 1] if i else _ZERO
        prev_v = self.cum_v[i - 1] if i else _ZERO
        return prev_v + (amount - prev_q) * self.prices[i]

    def amount_for_value(self, value: Decimal) -> Decimal:
        if value >= self.total_v:
            return self.total_q
        i = bisect_left(self.cum_v, value)
        prev_q = self.cum_q[i - 1] if i else _ZERO
        prev_v = self.cum_v[i - 1] if i else _ZERO
        return prev_q + (value - prev_v) / self.prices[i]


def _token_levels(levels: Sequence[Level], unit: int) -> list[Level]:
    return [(price / unit, qty * unit) for price, qty in levels]


def walk_cex_cex(
    asks: Sequence[Level],
    bids: Sequence[Level],
    fees: LegFees,
    buy_unit: int,
    sell_unit: int,
    max_size_usd: Decimal,
) -> list[SizePoint]:
    buy = _Side(_token_levels(asks, buy_unit))
    sell = _Side(_token_levels(bids, sell_unit))
    k_buy = 1 - fees.taker_buy
    k_wd = 1 - fees.withdraw_pct
    k_sell = 1 - fees.taker_sell
    c = k_buy * k_wd
    if c <= 0 or buy.total_q <= 0 or sell.total_q <= 0:
        return []

    lo = fees.withdraw_fixed / c
    if fees.withdraw_min is not None:
        lo = max(lo, fees.withdraw_min / k_buy)
    if fees.deposit_min is not None:
        lo = max(lo, (fees.deposit_min + fees.withdraw_fixed) / c)
    hi = min(buy.total_q, (sell.total_q + fees.withdraw_fixed) / c,
             buy.amount_for_value(max_size_usd))
    if fees.withdraw_max is not None:
        hi = min(hi, fees.withdraw_max / k_buy)
    if hi <= 0 or lo > hi:
        return []

    xs = {x for x in buy.cum_q if lo < x < hi}
    xs |= {(r + fees.withdraw_fixed) / c for r in sell.cum_q if lo < (r + fees.withdraw_fixed) / c < hi}
    xs |= {lo, hi}
    points: list[SizePoint] = []
    for x in sorted(xs):
        if x <= 0:
            continue
        cost = buy.value(x)
        withdrawn = x * k_buy
        received = withdrawn * k_wd - fees.withdraw_fixed
        gross_out = sell.value(received)
        if cost is None or gross_out is None or cost <= 0 or received <= 0:
            continue
        usd_out = gross_out * k_sell
        net = usd_out - cost
        points.append(SizePoint(cost, x, withdrawn, received, usd_out, net, net / cost * _HUNDRED))
    if not points:
        return []
    best_index = max(range(len(points)), key=lambda i: points[i].net_usd)
    return points[: best_index + 1]


def choose_size(
    points: Sequence[SizePoint], required_pct: Decimal, min_net_usd: Decimal
) -> SizePoint | None:
    ok = [p for p in points if p.net_pct >= required_pct and p.net_usd >= min_net_usd]
    return max(ok, key=lambda p: p.net_usd) if ok else None


def sell_value(bids: Sequence[Level], tokens: Decimal, sell_unit: int, taker: Decimal) -> Decimal | None:
    value = _Side(_token_levels(bids, sell_unit)).value(tokens)
    return None if value is None else value * (1 - taker)

from __future__ import annotations

from decimal import Decimal as D

from hypothesis import given, settings
from hypothesis import strategies as st

from arbmon.engine.sizing import LegFees, choose_size, sell_value, walk_cex_cex

ZERO = LegFees(D(0), D(0), D(0), D(0), None, None, None)
CAP = D(10_000)


def test_single_level_with_taker_fees() -> None:
    fees = LegFees(D("0.001"), D("0.001"), D(0), D(0), None, None, None)
    points = walk_cex_cex([(D(1), D(1000))], [(D("1.10"), D(1000))], fees, 1, 1, CAP)
    best = points[-1]
    assert best.cost_usd == D(1000)
    assert best.tokens_received == D("999.000")
    assert best.net_usd == D("1.10") * D("999") * D("0.999") - D(1000)


def test_optimum_stops_where_marginal_profit_ends() -> None:
    asks = [(D("1.0"), D(100)), (D("1.2"), D(100))]
    bids = [(D("1.15"), D(150)), (D("0.9"), D(100))]
    best = walk_cex_cex(asks, bids, ZERO, 1, 1, CAP)[-1]
    assert (best.cost_usd, best.net_usd) == (D(100), D(15))


def test_fixed_withdraw_fee_makes_small_trade_infeasible() -> None:
    fees = LegFees(D("0.001"), D("0.001"), D(5), D(0), None, None, None)
    points = walk_cex_cex([(D(1), D(10))], [(D("1.1"), D(10))], fees, 1, 1, CAP)
    assert choose_size(points, D(3), D(15)) is None


def test_units_are_normalised_to_tokens() -> None:
    # 1000SATS listing: 0.3 USDT за 1000 токенов, 10 units = 10 000 токенов
    points = walk_cex_cex([(D("0.3"), D(10))], [(D("0.00033"), D(20_000))], ZERO, 1000, 1, CAP)
    best = points[-1]
    assert best.tokens_gross == D(10_000)
    assert best.cost_usd == D("3.0") and best.net_pct == D(10)


def test_withdraw_max_and_size_cap() -> None:
    capped = LegFees(D(0), D(0), D(0), D(0), None, D(100), None)
    assert walk_cex_cex([(D(1), D(1000))], [(D("1.2"), D(1000))], capped, 1, 1, CAP)[-1].cost_usd == D(100)
    assert walk_cex_cex([(D(1), D(1000))], [(D("1.2"), D(1000))], ZERO, 1, 1, D(50))[-1].cost_usd == D(50)


def test_choose_size_prefers_largest_net_that_meets_margin() -> None:
    asks = [(D("1.00"), D(100)), (D("1.08"), D(1000))]
    bids = [(D("1.20"), D(100)), (D("1.10"), D(1000))]
    points = walk_cex_cex(asks, bids, ZERO, 1, 1, CAP)
    best = choose_size(points, D(5), D(15))
    assert best is not None and best.cost_usd == D(100)  # 20 % на 100; дальше только ~1.9 %
    assert choose_size(points, D(1), D(15)) == points[-1]


def test_sell_value_walks_bids() -> None:
    bids = [(D(2), D(10)), (D(1), D(10))]
    assert sell_value(bids, D(15), 1, D(0)) == D(25)
    assert sell_value(bids, D(25), 1, D(0)) is None


@settings(max_examples=60, deadline=None)
@given(
    ask_prices=st.lists(st.decimals("0.5", "2", places=3), min_size=1, max_size=6),
    bid_prices=st.lists(st.decimals("0.5", "2", places=3), min_size=1, max_size=6),
    qty=st.decimals("1", "50", places=1),
)
def test_optimum_beats_any_grid_size(ask_prices: list[D], bid_prices: list[D], qty: D) -> None:
    asks = [(p, qty) for p in sorted(ask_prices)]
    bids = [(p, qty) for p in sorted(bid_prices, reverse=True)]
    points = walk_cex_cex(asks, bids, ZERO, 1, 1, CAP)
    if not points:
        return
    best = max(p.net_usd for p in points)
    total = qty * len(asks)
    depth = qty * len(bids)
    for i in range(1, 21):
        x = min(total, depth) * i / 20
        cost = D(0)
        remaining = x
        for price, q in asks:
            take = min(q, remaining)
            cost += take * price
            remaining -= take
        value = sell_value(bids, x, 1, D(0))
        assert value is not None
        # без комиссий и минимумов lo = 0, а сделка нулевого размера не точка: у убыточного маршрута супремум (x -> 0) не достигается; для алерта важен только положительный оптимум, а «не торговать» (0) доступно всегда
        assert max(best, D(0)) >= value - cost - D("1e-18")

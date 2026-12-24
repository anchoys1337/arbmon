from __future__ import annotations

from arbmon.core.clock import FakeClock
from arbmon.engine.identity_watch import IdentityWatch
from arbmon.engine.routes import build_routes
from tests.helpers import listing, make_state, one_row, usdt_row

OTHER = "0x" + "2" * 40


def test_unknown_network_codes_are_reported_once() -> None:
    state = make_state(FakeClock(), {"mexc": [usdt_row("mexc"),
                                              one_row("mexc", cur="XYZ", code="WEIRDNET")]})
    watch = IdentityWatch(state)
    notices = watch.check()
    assert len(notices) == 1 and "mexc:WEIRDNET" in notices[0]
    assert watch.check() == []


def test_ticker_collision_never_routes_and_new_ones_reach_admin() -> None:
    state = make_state(FakeClock(), {"mexc": [usdt_row("mexc"), one_row("mexc")],
                                     "binance": [usdt_row("binance"), one_row("binance")]})
    state.update_listings("mexc", {"ONE/USDT": listing("mexc")})
    state.update_listings("binance", {"ONE/USDT": listing("binance")})
    watch = IdentityWatch(state)
    assert watch.check() == []  # базовая линия: контракты совпадают
    moved = [usdt_row("binance"), one_row("binance", contract=OTHER)]
    for _ in range(2):  # смена контракта подтверждается двумя одинаковыми опросами подряд
        state.update_rows("binance", moved)
        state.tracker.apply("binance", moved)
    assert build_routes(state) == []  # один тикер, разные контракты: gate 1, маршрута нет
    notices = watch.check()
    assert len(notices) == 1 and "TICKER_COLLISION ONE (ethereum)" in notices[0]
    assert watch.check() == []


def test_ticker_collision_notice_counts_overflow_past_max_items() -> None:
    # больше _MAX_ITEMS(20) новых коллизий разом -> "и ещё N" как у unknown-codes
    bases = [f"TOK{i}" for i in range(25)]
    mexc_rows = [usdt_row("mexc")] + [one_row("mexc", cur=b) for b in bases]
    binance_rows = [usdt_row("binance")] + [one_row("binance", cur=b) for b in bases]
    state = make_state(FakeClock(), {"mexc": mexc_rows, "binance": binance_rows})
    watch = IdentityWatch(state)
    assert watch.check() == []  # базовая линия: контракты совпадают

    moved = [usdt_row("binance")] + [one_row("binance", cur=b, contract=OTHER) for b in bases]
    for _ in range(2):
        state.update_rows("binance", moved)
        state.tracker.apply("binance", moved)

    notices = watch.check()
    assert len(notices) == 1
    assert notices[0].count("TICKER_COLLISION") == 20 and " и ещё 5" in notices[0]

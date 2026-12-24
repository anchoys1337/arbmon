from __future__ import annotations

from typing import Any

from arbmon.core.clock import FakeClock
from arbmon.engine.state import MarketState
from arbmon.ops.check import check_report, parse_target, run_check, to_plain
from tests.fakes import FakeExchange
from tests.helpers import ONE, config, listing, make_state, one_row, ticker, usdt_row

CREDS = {"apiKey": "k", "secret": "s"}


def one_state(clock: FakeClock) -> MarketState:
    state = make_state(clock, {"mexc": [usdt_row("mexc"), one_row("mexc")],
                               "binance": [usdt_row("binance"), one_row("binance", dep=False)]})
    state.update_listings("mexc", {"ONE/USDT": listing("mexc")})
    state.update_listings("binance", {"ONE/USDT": listing("binance")})
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0400")}, clock.now())
    return state


def test_check_report_explains_routes_and_statuses() -> None:
    clock = FakeClock()
    text = to_plain(check_report(one_state(clock), "one", clock.now()))
    assert "маршрутов 2" in text and "ETH→ethereum 0x799a…a41e" in text
    # строка маршрута показывает рынки и коды сетей обеих ног
    assert ("mexc ONE/USDT@ETH → binance ONE/USDT@ETH (ethereum): вывод OPEN · депозит CLOSED · "
           "gross +50.0% · WATCH") in text


def test_check_by_chain_and_address() -> None:
    clock = FakeClock()
    target = "ethereum:" + ONE.upper().replace("0X", "0x")  # регистр вроде checksum нормализуется
    assert parse_target(target) == (None, f"ethereum:{ONE}")
    assert parse_target("ONE") == ("ONE", None)
    assert "маршрутов 2" in check_report(one_state(clock), target, clock.now())


def test_check_report_hints_when_nothing_matches() -> None:
    state = make_state(FakeClock(), {})
    assert "маршрутов нет" in check_report(state, "NOPE", 0.0)


async def test_run_check_reports_net_from_order_books_and_closes_exchanges() -> None:
    clock = FakeClock()
    fakes = {"mexc": FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000"),
             "binance": FakeExchange("binance", bid="0.0153", ask="0.0400")}
    report, failures = await run_check(
        config(), lambda ex_id: CREDS, clock, "ONE",
        exchange_ids=list(fakes), exchange_factory=lambda ex_id, creds: fakes[ex_id])
    text = to_plain(report)
    assert failures == {} and all(f.closed for f in fakes.values())
    # строка маршрута показывает рынки и коды сетей обеих ног
    assert ("mexc ONE/USDT@ETH → binance ONE/USDT@ETH (ethereum): вывод OPEN · депозит OPEN · "
           "gross +50.0% · LIVE") in text
    # 400k ONE за $4,080; после комиссий тейкера и вывода 120 ONE: +$2,026 (+49.7 %)
    assert "✅ net +49.7% на $4,080 (+$2,026), нужно ≥ 8.3%" in text


async def test_run_check_redacts_query_strings_in_failures() -> None:
    clock = FakeClock()

    class BrokenExchange(FakeExchange):
        async def load_markets(self, reload: bool = False) -> dict[str, Any]:
            raise RuntimeError("GET https://api.mexc.com/x?signature=SECRET&timestamp=1 500")

    fakes = {"mexc": BrokenExchange("mexc", bid="0.0100", ask="0.0102")}
    _, failures = await run_check(
        config(), lambda ex_id: CREDS, clock, "ONE",
        exchange_ids=list(fakes), exchange_factory=lambda ex_id, creds: fakes[ex_id])
    assert "signature=SECRET" not in failures["mexc"]
    assert "?<redacted>" in failures["mexc"]


def test_check_report_caps_routes_and_counts_the_rest() -> None:
    # список маршрутов ограничен 40 строками, остальное — одной строкой счётчика
    clock = FakeClock()
    exchange_ids = [f"ex{i}" for i in range(7)]  # 7 бирж -> 7*6 = 42 маршрута на один токен
    rows = {ex: [usdt_row(ex), one_row(ex)] for ex in exchange_ids}
    state = make_state(clock, rows)
    for ex in exchange_ids:
        state.update_listings(ex, {"ONE/USDT": listing(ex)})
        state.update_tickers(ex, {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    text = check_report(state, "ONE", clock.now())
    assert "маршрутов 42" in text
    assert text.count(" → ") == 40
    assert "… и ещё 2 маршрутов" in text

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import structlog

from arbmon.core.clock import FakeClock
from arbmon.core.models import EdgeStatus, OrderBook
from arbmon.core.vol import MidHistory
from arbmon.engine.filters import Gate
from arbmon.engine.screener import Screener
from arbmon.engine.verifier import Verifier
from tests.helpers import config, listing, make_state, one_row, ticker, usdt_row
from tests.helpers_opps import FakeBookSource

EXCHANGES = {"mexc": SimpleNamespace(id="mexc"), "binance": SimpleNamespace(id="binance")}


def setup(clock: FakeClock, sell_bid: str = "0.0153", unit: int = 1,
         withdraw_fee_fixed: D = D(120), withdraw_max: D | None = None,
         sell_confirmations: int = 12, **mexc_extra):  # type: ignore[no-untyped-def]
    state = make_state(clock, {
        "mexc": [usdt_row("mexc", "ERC20"),
                 one_row("mexc", code="ERC20", withdraw_fee_fixed=withdraw_fee_fixed,
                         withdraw_max=withdraw_max, **mexc_extra)],
        "binance": [usdt_row("binance"), one_row("binance", confirmations=sell_confirmations)],
    })
    state.update_listings("mexc", {"ONE/USDT": listing("mexc", unit=unit)})
    state.update_listings("binance", {"ONE/USDT": listing("binance")})
    state.update_tickers(
        "mexc", {"ONE/USDT": ticker(str(D("0.0100") * unit), str(D("0.0102") * unit))}, clock.now()
    )
    # ask 0.0400 остаётся выше любого проверяемого bid: перевёрнутый топ книги считается бракованными данными
    state.update_tickers("binance", {"ONE/USDT": ticker(sell_bid, "0.0400")}, clock.now())
    books = FakeBookSource({
        ("mexc", "ONE/USDT"): OrderBook("mexc", "ONE/USDT", ((D("0.0100") * unit, D(10**6) / unit),),
                                        ((D("0.0102") * unit, D(400_000) / unit),), clock.now()),
        ("binance", "ONE/USDT"): OrderBook("binance", "ONE/USDT", ((D(sell_bid), D(10**6)),),
                                           ((D("0.0400"), D(10**6)),), clock.now()),
    })
    verifier = Verifier(state, EXCHANGES, config(), clock, fetch_book=books)
    live, _ = Screener(state, config().thresholds).scan(clock.now())
    return verifier, live[0], books


async def test_profitable_route_is_verified_with_best_size() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock, sell_confirmations=64)
    opp = await verifier.verify(cand, clock.now())
    assert not isinstance(opp, Gate)
    assert opp.confidence == "HIGH" and not opp.anomaly
    assert opp.point.cost_usd == D("0.0102") * 400_000  # вся сторона ask прибыльна
    assert opp.point.net_pct > opp.required_pct
    # разные значения на ногах: подтверждает, что eta читает именно sell_state, а не дефолт цепи
    assert opp.eta_s == 15 * 60 + 64 * 12


async def test_unprofitable_route_hits_negative_cache() -> None:
    clock = FakeClock()
    # +5.4% gross; net ~5.15% после комиссий — ниже требуемых ~8.34% из-за волатильности/ETA, а не из-за комиссий
    verifier, cand, _ = setup(clock, sell_bid="0.01075")
    assert await verifier.verify(cand, clock.now()) is Gate.NET
    assert verifier.counter.snapshot()[Gate.NET] == 1
    clock.advance(60)
    assert not verifier.should_verify(cand)
    clock.advance(300)
    assert verifier.should_verify(cand)


async def test_reverify_interval_and_degraded_confidence() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock, withdraw_degraded=True)
    opp = await verifier.verify(cand, clock.now())
    assert not isinstance(opp, Gate) and opp.confidence == "MEDIUM"
    clock.advance(10)
    assert not verifier.should_verify(cand)
    clock.advance(21)
    assert verifier.should_verify(cand)


async def test_anomaly_flag() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock, sell_bid="0.0300")
    opp = await verifier.verify(cand, clock.now())
    assert not isinstance(opp, Gate) and opp.anomaly


async def test_wallet_fee_and_max_convert_lot_to_token() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock, unit=1000, withdraw_fee_fixed=D(2), withdraw_max=D(400))
    ev = await verifier.evaluate(cand)
    assert not isinstance(ev, Gate)
    assert ev.fees.withdraw_fixed == D(2) * 1000  # кошелёк отдаёт лоты, не токены
    assert ev.fees.withdraw_max == D(400) * 1000


async def test_wallet_fee_in_tokens_can_flip_to_net_rejection() -> None:
    clock = FakeClock()
    # тот же номинал 120, что в профитном сценарии, но теперь это лоты: 120_000 токенов комиссии, а не 120
    verifier, cand, _ = setup(clock, unit=1000)
    assert await verifier.verify(cand, clock.now()) is Gate.NET


async def test_fresh_status_closed_returns_transfer_without_book_fetch() -> None:
    clock = FakeClock()
    verifier, cand, books = setup(clock)
    closed = one_row("mexc", code="ERC20", wd=False, withdraw_fee_fixed=D(120))
    for _ in range(2):  # второй опрос подряд с тем же статусом подтверждает переход в WalletStatusTracker
        verifier._state.tracker.apply("mexc", [usdt_row("mexc", "ERC20"), closed])
    assert await verifier.verify(cand, clock.now()) is Gate.TRANSFER
    assert books.calls == 0  # свежий статус проверяется до похода за стаканами
    assert verifier.counter.snapshot()[Gate.TRANSFER] == 1


async def test_fresh_status_degraded_gives_medium_confidence() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock)
    degraded = one_row("mexc", code="ERC20", withdraw_fee_fixed=D(120), withdraw_degraded=True)
    for _ in range(2):
        verifier._state.tracker.apply("mexc", [usdt_row("mexc", "ERC20"), degraded])
    opp = await verifier.verify(cand, clock.now())
    assert not isinstance(opp, Gate)
    assert opp.confidence == "MEDIUM"
    assert opp.withdraw_status is EdgeStatus.DEGRADED  # свежий статус, а не устаревший из кандидата


async def test_sigma_missing_on_one_venue_falls_back_to_default() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock)
    history = MidHistory()
    base_ts = clock.now() - 21 * 60
    for i in range(21):
        history.add(base_ts + i * 60, D("0.0102"))  # спокойная цена: реальная сигма покупки ~0
    verifier._state.mids[("mexc", "ONE/USDT")] = history
    ev = await verifier.evaluate(cand)
    assert not isinstance(ev, Gate)
    # дефолт для площадки продажи (без истории) побеждает, а не спокойная сигма площадки покупки
    assert ev.required.quantize(D("0.01")) == D("8.34")
    assert ev.required > config().thresholds.min_net_pct


async def test_book_fetch_error_returns_gate_error_without_negative_cache() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock)

    async def raise_fetch(ex: SimpleNamespace, symbol: str, clk: FakeClock) -> OrderBook:
        raise RuntimeError("boom")

    broken = Verifier(verifier._state, EXCHANGES, config(), clock, fetch_book=raise_fetch)
    assert await broken.verify(cand, clock.now()) is Gate.ERROR
    assert broken.counter.snapshot()[Gate.ERROR] == 1
    assert not broken.should_verify(cand)
    clock.advance(config().thresholds.active_reverify_s)
    assert broken.should_verify(cand)  # интервал переверификации истёк, негативный кэш тут ни при чём


async def test_empty_order_book_side_returns_gate_error() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock)
    empty_books = FakeBookSource({
        ("mexc", "ONE/USDT"): OrderBook("mexc", "ONE/USDT", ((D("0.0100"), D(10**6)),),
                                        ((D("0.0102"), D(400_000)),), clock.now()),
        ("binance", "ONE/USDT"): OrderBook("binance", "ONE/USDT", (),
                                           ((D("0.0400"), D(10**6)),), clock.now()),
    })
    broken = Verifier(verifier._state, EXCHANGES, config(), clock, fetch_book=empty_books)
    assert await broken.verify(cand, clock.now()) is Gate.ERROR  # пустая сторона книги — это сбой данных, не NET


async def test_invalidate_edges_clears_negative_cache_immediately() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock, sell_bid="0.01075")
    assert await verifier.verify(cand, clock.now()) is Gate.NET
    assert not verifier.should_verify(cand)
    verifier.invalidate_edges({cand.route.sell.key})
    assert verifier.should_verify(cand)  # событие статуса переигрывает негативный кэш немедленно


async def test_should_verify_uses_monotonic_not_wall_clock() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock)
    opp = await verifier.verify(cand, clock.now())
    assert not isinstance(opp, Gate)
    assert not verifier.should_verify(cand)
    clock._now -= 3600  # двигаем только настенные часы: публичного способа у FakeClock нет
    assert not verifier.should_verify(cand)
    clock.advance(config().thresholds.active_reverify_s)
    assert verifier.should_verify(cand)


# --- закрытие, замеченное одним опросом, не алертится как OPEN ---


async def test_withdraw_closure_seen_once_blocks_until_it_reopens() -> None:
    clock = FakeClock()
    verifier, cand, books = setup(clock)
    tracker = verifier._state.tracker
    closed = one_row("mexc", code="ERC20", wd=False, withdraw_fee_fixed=D(120))
    tracker.apply("mexc", [usdt_row("mexc", "ERC20"), closed])  # один опрос: ещё не подтверждено
    assert verifier._state.edge_status(cand.route.buy.key, "withdraw") is EdgeStatus.OPEN
    assert await verifier.verify(cand, clock.now()) is Gate.TRANSFER
    assert books.calls == 0  # до похода за стаканами
    reopened = one_row("mexc", code="ERC20", withdraw_fee_fixed=D(120))
    tracker.apply("mexc", [usdt_row("mexc", "ERC20"), reopened])
    assert not isinstance(await verifier.verify(cand, clock.now()), Gate)


async def test_pending_deposit_closure_or_missing_row_blocks_the_sell_leg() -> None:
    clock = FakeClock()
    verifier, cand, books = setup(clock)
    tracker = verifier._state.tracker
    tracker.apply("binance", [usdt_row("binance"), one_row("binance", dep=False)])
    assert await verifier.verify(cand, clock.now()) is Gate.TRANSFER
    tracker.apply("binance", [usdt_row("binance"), one_row("binance")])  # снова открыт
    tracker.apply("binance", [usdt_row("binance")])  # строка пропала: UNKNOWN в ожидании
    assert await verifier.verify(cand, clock.now()) is Gate.TRANSFER
    assert books.calls == 0


async def test_pending_degraded_does_not_block() -> None:
    clock = FakeClock()
    verifier, cand, _ = setup(clock)
    degraded = one_row("mexc", code="ERC20", withdraw_fee_fixed=D(120), withdraw_degraded=True)
    verifier._state.tracker.apply("mexc", [usdt_row("mexc", "ERC20"), degraded])
    opp = await verifier.verify(cand, clock.now())
    assert not isinstance(opp, Gate)
    assert opp.confidence == "HIGH"  # подтверждённый статус всё ещё OPEN


# --- медленная биржа не держит весь цикл: таймаут стакана и breaker ---


def breaker_events(logs: list[dict[str, object]]) -> list[object]:
    return [e.get("exchange") for e in logs if e["event"] == "book_breaker_open"]


async def test_slow_book_times_out_and_breaker_skips_the_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("arbmon.engine.verifier._BOOK_TIMEOUT_S", 0.05)
    clock = FakeClock()
    base, cand, books = setup(clock)
    calls = {"mexc": 0, "binance": 0}

    async def slow_binance(ex: SimpleNamespace, symbol: str, clk: FakeClock) -> OrderBook:
        calls[ex.id] += 1
        if ex.id == "binance":
            await asyncio.sleep(10)
        return await books(ex, symbol, clk)

    verifier = Verifier(base._state, EXCHANGES, config(), clock, fetch_book=slow_binance)
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            started = time.monotonic()
            assert await verifier.verify(cand, clock.now()) is Gate.ERROR
            assert time.monotonic() - started < 2  # ждём таймаут, а не 10 с чужого сна
            clock.advance(30)
        assert calls == {"mexc": 3, "binance": 3}
        # три ошибки подряд: 60 с маршруты через binance не ходят за стаканами вовсе
        assert await verifier.verify(cand, clock.now()) is Gate.ERROR
        assert calls == {"mexc": 3, "binance": 3}
        clock.advance(31)  # breaker закрылся через 60 с — новая попытка
        assert await verifier.verify(cand, clock.now()) is Gate.ERROR
        assert calls == {"mexc": 4, "binance": 4}
    assert breaker_events(logs) == ["binance", "binance"]  # по записи на каждое открытие


async def test_breaker_counts_consecutive_errors_per_exchange_and_success_resets() -> None:
    clock = FakeClock()
    base, cand, books = setup(clock)
    failing = {"mexc"}  # нога покупки
    calls = {"mexc": 0, "binance": 0}

    async def flaky(ex: SimpleNamespace, symbol: str, clk: FakeClock) -> OrderBook:
        calls[ex.id] += 1
        if ex.id in failing:
            raise RuntimeError("503")
        return await books(ex, symbol, clk)

    verifier = Verifier(base._state, EXCHANGES, config(), clock, fetch_book=flaky)
    with structlog.testing.capture_logs() as logs:
        for _ in range(2):
            assert await verifier.verify(cand, clock.now()) is Gate.ERROR
        failing.clear()
        assert not isinstance(await verifier.verify(cand, clock.now()), Gate)  # успех сбрасывает
        failing.add("mexc")
        for _ in range(2):
            assert await verifier.verify(cand, clock.now()) is Gate.ERROR
        assert breaker_events(logs) == []  # ни разу не было трёх ошибок подряд
        assert await verifier.verify(cand, clock.now()) is Gate.ERROR
        assert breaker_events(logs) == ["mexc"]
    before = dict(calls)
    assert await verifier.verify(cand, clock.now()) is Gate.ERROR  # breaker на ноге покупки
    assert calls == before

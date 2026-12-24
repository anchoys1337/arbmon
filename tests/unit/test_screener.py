from __future__ import annotations

from decimal import Decimal

from arbmon.core.clock import FakeClock
from arbmon.core.models import EdgeStatus
from arbmon.engine.filters import Gate
from arbmon.engine.routes import RouteKind, build_routes, classify
from arbmon.engine.screener import Screener
from arbmon.engine.state import MarketState
from tests.helpers import config, listing, make_state, one_row, ticker, usdt_row

ONE_ASSET_KEY = "ethereum:0x799a4202c12ca952cb311598a024c80ed371a41e"


def two_exchange_state(clock: FakeClock, mexc_wd: bool = True, binance_dep: bool = True):  # type: ignore[no-untyped-def]
    state = make_state(clock, {
        "mexc": [usdt_row("mexc", "ERC20"), one_row("mexc", wd=mexc_wd, code="ERC20")],
        "binance": [usdt_row("binance"), one_row("binance", dep=binance_dep)],
    })
    state.update_listings("mexc", {"ONE/USDT": listing("mexc")})
    state.update_listings("binance", {"ONE/USDT": listing("binance")})
    return state


def three_exchange_state(clock: FakeClock) -> MarketState:
    state = make_state(clock, {
        "mexc": [usdt_row("mexc", "ERC20"), one_row("mexc", code="ERC20")],
        "binance": [usdt_row("binance"), one_row("binance")],
        "gate": [usdt_row("gate"), one_row("gate")],
    })
    state.update_listings("mexc", {"ONE/USDT": listing("mexc")})
    state.update_listings("binance", {"ONE/USDT": listing("binance")})
    state.update_listings("gate", {"ONE/USDT": listing("gate")})
    return state


def test_routes_join_by_contract_and_chain() -> None:
    state = two_exchange_state(FakeClock())
    keys = {r.route_key for r in build_routes(state)}
    assert len(keys) == 2
    route = next(r for r in build_routes(state) if r.buy.listing.exchange == "mexc")
    assert route.group_key == "binance:ONE" and route.chain == "ethereum"


def test_classify_watch_when_one_edge_closed() -> None:
    state = two_exchange_state(FakeClock(), binance_dep=False)
    route = next(r for r in build_routes(state) if r.buy.listing.exchange == "mexc")
    assert classify(route, state) == (RouteKind.WATCH, EdgeStatus.OPEN, EdgeStatus.CLOSED)


def test_screener_live_candidate_and_strict_gross_threshold() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0154")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    assert [c.route.buy.listing.exchange for c in live] == ["mexc"] and watch == []
    assert live[0].gross_pct == (Decimal("0.0153") - Decimal("0.0102")) / Decimal("0.0102") * 100

    state.update_tickers("binance", {"ONE/USDT": ticker("0.01071", "0.0108")}, clock.now())
    screener = Screener(state, config().thresholds)
    live, _ = screener.scan(clock.now())  # ровно +5.0% gross не должен проходить (строгое условие)
    assert live == [] and screener.counter.snapshot()[Gate.GROSS] >= 1


def test_watch_candidate_needs_ten_percent() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock, binance_dep=False)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0154")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    assert live == [] and [c.kind for c in watch] == [RouteKind.WATCH]


def test_stale_tickers_and_low_volume_rejected_fresh_listing_exempt() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102", "500")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0154")}, clock.now())
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now())[0] == []
    assert screener.counter.snapshot()[Gate.LIQUIDITY] >= 1
    state.update_listings("mexc", {"ONE/USDT": listing("mexc", first_seen=clock.now() - 3600)})
    assert len(Screener(state, config().thresholds).scan(clock.now())[0]) == 1
    clock.advance(16)
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now())[0] == []
    assert screener.counter.snapshot()[Gate.FRESHNESS] >= 1


def test_unit_mismatch_quarantines_asset() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0101")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert "ethereum:0x799a4202c12ca952cb311598a024c80ed371a41e" in state.quarantine
    assert len(screener.drain_notices()) == 1 and screener.drain_notices() == []


def test_one_sided_mismatch_mexc_bid_missing_quarantines() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers(
        "mexc", {"ONE/USDT": {"bid": None, "ask": 0.0101, "quoteVolume": 50000.0}}, clock.now()
    )
    state.update_tickers("binance", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state.quarantine
    assert len(screener.drain_notices()) == 1


def test_one_sided_mismatch_binance_ask_missing_quarantines() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0101")}, clock.now())
    state.update_tickers(
        "binance", {"ONE/USDT": {"bid": 10.0, "ask": None, "quoteVolume": 50000.0}}, clock.now()
    )
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state.quarantine
    assert len(screener.drain_notices()) == 1


def test_wide_book_on_mismatched_venue_quarantines() -> None:
    # под старой mid-проверкой этот случай проходил незамеченным: mid сбивается широким спредом, executable ratio — нет
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("1.0", "10.0")}, clock.now())
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state.quarantine


def test_stray_far_ask_on_third_venue_does_not_quarantine() -> None:
    clock = FakeClock()
    state = three_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0111", "0.0112")}, clock.now())
    state.update_tickers("gate", {"ONE/USDT": ticker("0.0101", "2.0")}, clock.now())
    live, _watch = Screener(state, config().thresholds).scan(clock.now())
    assert any(
        c.route.buy.listing.exchange == "mexc" and c.route.sell.listing.exchange == "binance"
        for c in live
    )
    assert state.quarantine == {}


def test_quarantine_expires_and_can_rearm() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    thresholds = config().thresholds
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0101")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    screener = Screener(state, thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state.quarantine
    assert len(screener.drain_notices()) == 1

    clock.advance(thresholds.unit_quarantine_s + 1)  # тот же перекос цен всё ещё активен -> должен вооружиться снова
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0101")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    state.mark_wallet_polled("mexc", clock.now())
    state.mark_wallet_polled("binance", clock.now())
    screener2 = Screener(state, thresholds)
    assert screener2.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state.quarantine
    assert len(screener2.drain_notices()) == 1

    clock.advance(thresholds.unit_quarantine_s + 1)  # на этот раз цены исправлены -> карантин снимается насовсем
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0154")}, clock.now())
    state.mark_wallet_polled("mexc", clock.now())
    state.mark_wallet_polled("binance", clock.now())
    screener3 = Screener(state, thresholds)
    live, _watch = screener3.scan(clock.now())
    assert [c.route.buy.listing.exchange for c in live] == ["mexc"]
    assert state.quarantine == {}


def test_end_of_scan_filter_drops_already_collected_candidate() -> None:
    clock = FakeClock()
    # порядок mexc, binance, gate: build_routes обходит mexc->binance раньше любого маршрута через gate,
    # так что фильтруется именно кандидат, уже попавший в live, а не проверка в начале цикла
    state = three_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0111", "0.0112")}, clock.now())
    state.update_tickers("gate", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    assert ONE_ASSET_KEY in state.quarantine
    assert not any(c.route.asset_key == ONE_ASSET_KEY for c in live)
    assert not any(c.route.asset_key == ONE_ASSET_KEY for c in watch)


def test_two_network_codes_same_chain_yield_unique_route_keys() -> None:
    clock = FakeClock()
    state = make_state(clock, {
        "mexc": [
            usdt_row("mexc", "ERC20"), usdt_row("mexc", "ETH"),
            one_row("mexc", code="ERC20", wd=True),
            one_row("mexc", code="ETH", wd=False),
        ],
        "binance": [usdt_row("binance"), one_row("binance")],
    })
    state.update_listings("mexc", {"ONE/USDT": listing("mexc")})
    state.update_listings("binance", {"ONE/USDT": listing("binance")})
    routes = build_routes(state)
    keys = [r.route_key for r in routes]
    assert len(keys) == len(set(keys))

    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0154")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    live_keys = {c.route.route_key for c in live}
    watch_keys = {c.route.route_key for c in watch}
    assert live_keys and watch_keys and not (live_keys & watch_keys)


def test_watch_boundary_ten_percent_inclusive_nine_ninety_nine_rejected() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock, binance_dep=False)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.9999", "1.0000")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("1.1000", "1.1001")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    assert live == [] and [c.kind for c in watch] == [RouteKind.WATCH]
    assert watch[0].gross_pct == Decimal(10)  # ровно на границе watch (>=) всё ещё проходит

    state.update_tickers("binance", {"ONE/USDT": ticker("1.0999", "1.1000")}, clock.now())
    screener = Screener(state, config().thresholds)
    live, watch = screener.scan(clock.now())
    assert live == [] and watch == []
    assert screener.counter.snapshot()[Gate.GROSS] >= 1


def test_negative_ticker_age_is_stale() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now() + 60)
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0154")}, clock.now())
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert screener.counter.snapshot()[Gate.FRESHNESS] >= 1


def test_combined_1000x_and_real_gap_quarantines_with_ratio_label() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("15.30", "15.40")}, clock.now())
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state.quarantine
    notices = screener.drain_notices()
    assert len(notices) == 1
    assert "1500x" in notices[0]


def test_real_large_spread_stays_live_not_quarantined() -> None:
    # ~+194%, как в кейсе $NEURAL: реальный спред, а не ошибка юнитов -> не карантин
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.0300", "0.0301")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    assert len(live) == 1 and watch == []
    assert state.quarantine == {}


def test_boundary_85x_per_token_ratio() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0099", "0.0100")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("0.8499", "0.8500")}, clock.now())
    live, watch = Screener(state, config().thresholds).scan(clock.now())
    assert len(live) == 1 and watch == []
    assert state.quarantine == {}

    state2 = two_exchange_state(clock)
    state2.update_tickers("mexc", {"ONE/USDT": ticker("0.0099", "0.0100")}, clock.now())
    state2.update_tickers("binance", {"ONE/USDT": ticker("0.8500", "0.8501")}, clock.now())
    screener2 = Screener(state2, config().thresholds)
    assert screener2.scan(clock.now()) == ([], [])
    assert ONE_ASSET_KEY in state2.quarantine


def fresh_prices(state: MarketState, clock: FakeClock, binance_bid: str = "0.0153") -> None:
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker(binance_bid, "0.0400")}, clock.now())


def test_routes_through_an_unstable_exchange_are_frozen_not_watched() -> None:
    # массовый флип: статусы биржи сейчас ничего не значат — маршрут ни LIVE, ни WATCH
    clock = FakeClock()
    state = two_exchange_state(clock)
    fresh_prices(state, clock)
    state.tracker.load({}, {}, {}, {"binance": 0})  # binance в режиме нестабильности
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert screener.frozen == {r.route_key for r in build_routes(state)}
    assert screener.counter.snapshot() == {}


def test_freshness_rejection_freezes_and_frozen_resets_each_scan() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    fresh_prices(state, clock)
    screener = Screener(state, config().thresholds)
    clock.advance(16)  # тикеры старше 15 с
    assert screener.scan(clock.now()) == ([], [])
    assert screener.frozen == {r.route_key for r in build_routes(state)}
    assert screener.counter.snapshot()[Gate.FRESHNESS] == 2
    fresh_prices(state, clock)
    live, _ = screener.scan(clock.now())
    assert len(live) == 1 and screener.frozen == set()


def test_genuine_rejections_are_not_frozen() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    fresh_prices(state, clock, binance_bid="0.0104")  # +2% gross: GROSS
    screener = Screener(state, config().thresholds)
    assert screener.scan(clock.now()) == ([], [])
    assert screener.frozen == set()

    blocked = two_exchange_state(clock, mexc_wd=False, binance_dep=False)  # оба ребра закрыты
    fresh_prices(blocked, clock)
    screener = Screener(blocked, config().thresholds)
    screener.scan(clock.now())
    assert screener.counter.snapshot()[Gate.TRANSFER] >= 1 and screener.frozen == set()

    thin = two_exchange_state(clock)
    thin.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0102", "500")}, clock.now())
    thin.update_tickers("binance", {"ONE/USDT": ticker("0.0153", "0.0400")}, clock.now())
    screener = Screener(thin, config().thresholds)
    screener.scan(clock.now())
    assert screener.counter.snapshot()[Gate.LIQUIDITY] >= 1 and screener.frozen == set()

    units = two_exchange_state(clock)
    units.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0101")}, clock.now())
    units.update_tickers("binance", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    screener = Screener(units, config().thresholds)
    screener.scan(clock.now())  # карантин по единицам
    screener.scan(clock.now())  # и уже в карантине
    assert screener.counter.snapshot()[Gate.IDENTITY] >= 1 and screener.frozen == set()


def test_empty_wallet_snapshot_keeps_previous_rows_and_alias_map() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    assert state.alias_map.chain_for("binance", "ETH") == "ethereum"
    state.update_rows("binance", [])  # сбой опроса, а не делистинг всего
    assert state.alias_map.chain_for("binance", "ETH") == "ethereum"
    assert len(build_routes(state)) == 2


def test_quarantine_notice_is_in_russian() -> None:
    clock = FakeClock()
    state = two_exchange_state(clock)
    state.update_tickers("mexc", {"ONE/USDT": ticker("0.0100", "0.0101")}, clock.now())
    state.update_tickers("binance", {"ONE/USDT": ticker("10.0", "10.1")}, clock.now())
    screener = Screener(state, config().thresholds)
    screener.scan(clock.now())
    (notice,) = screener.drain_notices()
    assert notice.startswith("⚠️ карантин ethereum:0x799a") and "unit_overrides" in notice
    assert "Set " not in notice and "units?" not in notice

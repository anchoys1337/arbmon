from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from arbmon.alerts.formatter import (
    alert_keyboard,
    deposit_url,
    event_target,
    format_alert,
    format_event,
    format_watch,
    parse_callback,
    trade_url,
    withdraw_url,
)
from arbmon.alerts.queue import ChatKind
from arbmon.core.models import EdgeStatus, EventKind, NetworkKey, StatusEvent
from arbmon.engine.lifecycle import AlertGroup
from arbmon.engine.routes import RouteKind
from arbmon.engine.screener import Candidate
from tests.helpers_opps import make_opportunity, make_route

NOW = 1_790_000_000.0


class History:
    """Заглушка EdgeHistory: каждое ребро мигнуло дважды за 24 ч, последнее изменение — минуту назад."""

    def flaps_24h(self, key: NetworkKey, now: float) -> int:
        return 2

    def last_change_at(self, key: NetworkKey) -> float | None:
        return NOW - 60


def test_alert_lists_routes_statuses_fees_and_links() -> None:
    a = make_opportunity("gate", "binance", "30", "300")
    b = make_opportunity("mexc", "binance", "20", "200", confidence="MEDIUM")
    group = AlertGroup("binance:ONE/USDT", (a, b), {b.route.route_key: NOW - 3600})
    text = format_alert(group, NOW, History())
    assert "ONE" in text and "binance" in text and "HIGH" in text
    assert "+30.0%" in text and "+20.0%" in text
    assert "WATCH" in text and "миганий за 24ч: 2" in text and "1 мин назад" in text
    assert "1 ONE ≈ $1.00" in text  # комиссия вывода: токены и USD по средней цене покупки
    assert "0x799a" in text and "etherscan.io" in text
    assert "mexc.com/assets/withdraw/ONE" in text
    assert "binance.com/en/my/wallet/account/main/deposit/crypto/ONE" in text
    assert "SELL ONE/USDT" in text  # строка маршрута называет обе площадки


def test_alert_shows_withdraw_fee_in_listing_unit() -> None:
    # комиссия хранится в токенах, но печатается в единице листинга биржи (лоте)
    base_opp = make_opportunity("gate", "binance", "30", "300")
    lot_listing = replace(base_opp.route.buy.listing, unit_multiplier=1000)
    lot_route = replace(base_opp.route, buy=replace(base_opp.route.buy, listing=lot_listing))
    opp = replace(base_opp, route=lot_route, fees=replace(base_opp.fees, withdraw_fixed=Decimal(20000)))
    text = format_alert(AlertGroup("binance:ONE/USDT", (opp,), {}), NOW, History())
    assert "20 ONE" in text and "20000 " not in text


def test_alert_escapes_html() -> None:
    weird = make_opportunity("gate", "binance", "30", "300", symbol="A<B/USDT")
    weird_text = format_alert(AlertGroup("binance:A<B/USDT", (weird,), {}), NOW, History())
    assert "A&lt;B" in weird_text and "A<B" not in weird_text


def test_watch_and_events_texts() -> None:
    cand = Candidate(make_route("mexc", "binance"), RouteKind.WATCH, Decimal(50), Decimal(1),
                     Decimal("1.5"), EdgeStatus.OPEN, EdgeStatus.CLOSED, NOW)
    assert "👀" in format_watch(cand) and "депозит binance" in format_watch(cand)
    ev = StatusEvent(kind=EventKind.DEPOSIT_OPENED, exchange="binance", at=NOW, currency_id="ONE",
                     network_code="ETH", old="CLOSED", new="OPEN", flaps_24h=1, during_downtime=True)
    text = format_event(ev)
    assert "🔓" in text and "ДЕПОЗИТ" in text and "ONE" in text and "пока бот лежал" in text


def test_event_routing() -> None:
    key = NetworkKey("binance", "ONE", "ETH")
    opened = StatusEvent(kind=EventKind.DEPOSIT_OPENED, exchange="binance", at=NOW,
                         currency_id="ONE", network_code="ETH")
    assert event_target(opened, {key}) is ChatKind.EVENTS
    assert event_target(opened, set()) is None
    flip = StatusEvent(kind=EventKind.MASS_FLIP, exchange="gate", at=NOW)
    assert event_target(flip, set()) is ChatKind.ADMIN
    listed = StatusEvent(kind=EventKind.NEW_LISTING, exchange="mexc", at=NOW, detail="NEW/USDT")
    # spec §3.3: в events — только активы с маршрутом или WATCH; у нового листинга их ещё нет
    assert event_target(listed, set()) is ChatKind.ADMIN
    assert event_target(listed, {key}) is ChatKind.ADMIN


def test_keyboard_and_callback_parsing() -> None:
    kb = alert_keyboard(123456789)
    datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert all(d is not None and len(d.encode()) <= 64 for d in datas)
    assert parse_callback("rc:5") == ("rc", 5, None)
    assert parse_callback("mu:5:24") == ("mu", 5, 24)
    assert parse_callback("fb:5:0") == ("fb", 5, 0)
    assert parse_callback("zz:1") is None and parse_callback("rc:x") is None
    # строгий разбор: без знака, только ASCII-цифры, не длиннее 18 знаков
    assert parse_callback("rc:-5") is None
    assert parse_callback("mu:5:-1") is None
    assert parse_callback("rc:" + "9" * 19) is None
    assert parse_callback("rc:５") is None  # полноширинная цифра — не ASCII 0-9
    assert parse_callback("rc:" + "9" * 18) == ("rc", int("9" * 18), None)


def test_num_never_uses_scientific_notation() -> None:
    from arbmon.alerts.formatter import _num

    cases = [
        (Decimal(0), "0"),
        (Decimal(1), "1"),
        (Decimal(20), "20"),
        (Decimal("0.0102"), "0.0102"),
        (Decimal("0.0000001234"), "0.0000001234"),
        (Decimal(1234567), "1,234,570"),
        (Decimal(20000000), "20,000,000"),
        (Decimal("12.3456789"), "12.3457"),
    ]
    for value, expected in cases:
        assert _num(value) == expected


def test_alert_route_lines_name_both_markets_when_group_mixes_quotes() -> None:
    # одна биржа продажи, но разные котировки одного актива в одном алерте
    a = make_opportunity("gate", "binance", "30", "300", symbol="ONE/USDT")
    b = make_opportunity("mexc", "binance", "20", "200", confidence="MEDIUM", symbol="ONE/USDC")
    group = AlertGroup("binance:ONE", (a, b), {})
    text = format_alert(group, NOW, History())
    assert "SELL ONE/USDT" in text and "SELL ONE/USDC" in text


def test_page_urls() -> None:
    binance = "https://www.binance.com/en/trade/ONE_USDT?type=spot"
    assert trade_url("binance", "ONE", "USDT") == binance
    assert trade_url("okx", "ONE", "USDT") == "https://www.okx.com/trade-spot/one-usdt"
    assert withdraw_url("mexc", "one") == "https://www.mexc.com/assets/withdraw/ONE"
    assert deposit_url("okx", "ONE") == "https://www.okx.com/balance/recharge/one"
    assert trade_url("unknown", "ONE", "USDT") is None and deposit_url("unknown", "ONE") is None


def test_every_route_line_carries_its_confidence() -> None:
    a = make_opportunity("gate", "binance", "30", "300")
    b = make_opportunity("mexc", "binance", "20", "200", confidence="MEDIUM")
    lines = format_alert(AlertGroup("binance:ONE", (a, b), {}), NOW, History()).splitlines()
    first = next(line for line in lines if line.startswith("1) "))
    second = next(line for line in lines if line.startswith("2) "))
    assert first.endswith("· HIGH") and second.endswith("· MEDIUM")


def test_route_prices_are_per_listing_unit_like_the_exchange_shows() -> None:
    # 1000 токенов в лоте: биржа показывает цену лота, а не токена
    base_opp = make_opportunity("gate", "binance", "30", "300")
    lot_listing = replace(base_opp.route.buy.listing, unit_multiplier=1000)
    lot_route = replace(base_opp.route, buy=replace(base_opp.route.buy, listing=lot_listing))
    text = format_alert(AlertGroup("binance:ONE", (replace(base_opp, route=lot_route),), {}), NOW,
                        History())
    buy_line = next(line for line in text.splitlines() if line.strip().startswith("BUY"))
    assert "avg 1,000 " in buy_line  # $1 за токен * 1000 токенов в лоте
    assert "≈ $1.00" in buy_line  # комиссия в долларах по-прежнему считается за токен


def test_footer_lists_every_contract_of_the_displayed_routes() -> None:
    a = make_opportunity("gate", "binance", "30", "300")
    b_eth = make_opportunity("mexc", "binance", "20", "200")
    b = replace(b_eth, route=replace(b_eth.route, chain="bsc", contract="0x" + "2" * 40))
    text = format_alert(AlertGroup("binance:ONE", (a, b), {}), NOW, History())
    footer = next(line for line in text.splitlines() if line.startswith("Контракт"))
    assert "(ethereum)" in footer and "(bsc)" in footer
    assert "etherscan.io/token/0x799a" in footer and "bscscan.com/token/0x2222" in footer

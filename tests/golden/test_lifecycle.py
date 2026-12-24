from __future__ import annotations

from pathlib import Path

import pytest

from arbmon.core.clock import FakeClock
from arbmon.core.models import EventKind, StatusEvent
from arbmon.engine.filters import Gate
from arbmon.engine.lifecycle import Lifecycle
from arbmon.storage.db import connect, migrate
from arbmon.storage.repositories import MuteRepo, RouteStateRepo
from tests.helpers import config
from tests.helpers_opps import make_opportunity

HOUR = 3600.0


async def make_lifecycle(tmp_path: Path) -> tuple[Lifecycle, object]:
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    mutes = MuteRepo(db)
    await mutes.load()
    lc = Lifecycle(config().thresholds, RouteStateRepo(db), mutes)
    await lc.load()
    return lc, db


async def test_first_alert_then_cooldown_then_realert_on_growth(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    assert len(await lc.on_verified([make_opportunity("mexc", "binance", "20", "200")], clock.now())) == 1
    clock.advance(60)
    assert await lc.on_verified([make_opportunity("mexc", "binance", "22", "220")], clock.now()) == []
    clock.advance(60)
    assert len(await lc.on_verified([make_opportunity("mexc", "binance", "26", "260")], clock.now())) == 1
    clock.advance(16 * 60)
    assert len(await lc.on_verified([make_opportunity("mexc", "binance", "26", "260")], clock.now())) == 1
    await db.close()  # type: ignore[attr-defined]


async def test_one_alert_per_sell_market_with_top_routes(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opps = [make_opportunity(ex, "binance", pct, usd) for ex, pct, usd in
            [("mexc", "20", "200"), ("gate", "30", "300"), ("htx", "10", "100"), ("kucoin", "15", "150")]]
    groups = await lc.on_verified(opps, clock.now())
    assert len(groups) == 1 and groups[0].group_key == "binance:ONE"
    assert [o.route.buy.listing.exchange for o in groups[0].opportunities] == ["gate", "mexc", "kucoin"]
    await db.close()  # type: ignore[attr-defined]


async def test_chronic_spread_suppressed_until_status_event(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opp = make_opportunity("mexc", "binance", "20", "200")
    await lc.on_verified([opp], clock.now())
    clock.advance(6 * HOUR + 60)
    assert await lc.on_verified([opp], clock.now()) == []  # хронический
    lc.on_status_event(StatusEvent(kind=EventKind.DEPOSIT_OPENED, exchange="binance",
                                   at=clock.now(), currency_id="ONE", network_code="ETH"), clock.now())
    assert len(await lc.on_verified([opp], clock.now())) == 1
    await db.close()  # type: ignore[attr-defined]


async def test_restart_with_50_chronic_spreads_sends_nothing(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opps = [make_opportunity("mexc", "binance", "20", "200", symbol=f"T{i}/USDT") for i in range(50)]
    assert len(await lc.on_verified(opps, clock.now())) == 50
    clock.advance(7 * HOUR)
    await lc.on_verified(opps, clock.now())  # теперь хронический, состояние сохранено
    await db.close()  # type: ignore[attr-defined]
    restarted, db2 = await make_lifecycle(tmp_path)
    assert await restarted.on_verified(opps, clock.now()) == []
    await db2.close()  # type: ignore[attr-defined]


async def test_watch_note_once_per_day_and_watch_since_in_alert(tmp_path: Path) -> None:
    from decimal import Decimal

    from arbmon.core.models import EdgeStatus
    from arbmon.engine.routes import RouteKind
    from arbmon.engine.screener import Candidate
    from tests.helpers_opps import make_route

    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    cand = Candidate(make_route("mexc", "binance"), RouteKind.WATCH, Decimal(50), Decimal(1),
                     Decimal("1.5"), EdgeStatus.OPEN, EdgeStatus.CLOSED, clock.now())
    since = clock.now()
    assert len(await lc.on_watch([cand], clock.now())) == 1
    clock.advance(HOUR)
    assert await lc.on_watch([cand], clock.now()) == []
    clock.advance(24 * HOUR)
    assert len(await lc.on_watch([cand], clock.now())) == 1
    groups = await lc.on_verified([make_opportunity("mexc", "binance", "20", "200")], clock.now())
    assert groups[0].watch_since == {cand.route.route_key: since}
    await db.close()  # type: ignore[attr-defined]


async def test_mute_blocks_alerts(tmp_path: Path) -> None:
    clock = FakeClock()
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    mutes = MuteRepo(db)
    await mutes.load()
    await mutes.mute("base:ONE", clock.now() + HOUR)
    lc = Lifecycle(config().thresholds, RouteStateRepo(db), mutes)
    await lc.load()
    assert await lc.on_verified([make_opportunity("mexc", "binance", "20", "200")], clock.now()) == []
    await db.close()


@pytest.mark.parametrize("gap_hours, alerts", [(0.5, 0), (2, 1)])
async def test_reopen_after_gap_resets_chronic(tmp_path: Path, gap_hours: float, alerts: int) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opp = make_opportunity("mexc", "binance", "20", "200")
    await lc.on_verified([opp], clock.now())
    clock.advance(6 * HOUR + 60)
    assert await lc.on_verified([opp], clock.now()) == []  # уже хронический; last_seen обновлён
    await lc.close_missing(set(), clock.now())
    clock.advance(gap_hours * HOUR)
    assert len(await lc.on_verified([opp], clock.now())) == alerts
    await db.close()  # type: ignore[attr-defined]


# --- анти-спам и скрытие хронических маршрутов ---


async def test_hidden_top_route_dedups_then_alerts_once_it_ranks_top3(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opps = [make_opportunity(ex, "binance", pct, usd) for ex, pct, usd in
            [("mexc", "20", "200"), ("gate", "30", "300"), ("htx", "10", "100"), ("kucoin", "15", "150")]]
    groups = await lc.on_verified(opps, clock.now())
    assert len(groups) == 1
    assert [o.route.buy.listing.exchange for o in groups[0].opportunities] == ["gate", "mexc", "kucoin"]
    htx = opps[2]
    before = lc.counter.snapshot().get(Gate.DEDUP, 0)
    clock.advance(60)
    # htx не входит в топ-3: без этой защиты он пересылал бы тот же алерт на каждой сверке (~раз в 30с)
    assert await lc.on_verified([htx], clock.now()) == []
    clock.advance(60)
    assert await lc.on_verified([htx], clock.now()) == []
    assert lc.counter.snapshot()[Gate.DEDUP] == before + 2
    clock.advance(60)
    grown_htx = make_opportunity("htx", "binance", "10", "1000")  # теперь net_usd у htx самый большой
    groups2 = await lc.on_verified([grown_htx], clock.now())
    assert len(groups2) == 1
    assert groups2[0].opportunities[0].route.buy.listing.exchange == "htx"
    await db.close()  # type: ignore[attr-defined]


async def test_chronic_route_excluded_from_group_alert(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    a = make_opportunity("mexc", "binance", "20", "200")
    await lc.on_verified([a], clock.now())
    clock.advance(6 * HOUR + 60)
    assert await lc.on_verified([a], clock.now()) == []  # a теперь хронический
    b = make_opportunity("gate", "binance", "30", "300")
    groups = await lc.on_verified([a, b], clock.now())
    assert len(groups) == 1
    assert [o.route.buy.listing.exchange for o in groups[0].opportunities] == ["gate"]
    await db.close()  # type: ignore[attr-defined]


# --- после рестарта: сохранённый ACTIVE закрывается, база соседей по алерту не занижается,
# --- событие статуса до переиндексации маршрута учитывается ---


async def test_close_missing_closes_persisted_active_after_restart(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opp = make_opportunity("mexc", "binance", "20", "200")
    assert len(await lc.on_verified([opp], clock.now())) == 1
    await db.close()  # type: ignore[attr-defined]
    restarted, db2 = await make_lifecycle(tmp_path)  # _active пуст сразу после load()
    await restarted.close_missing(set(), clock.now())  # спред пропал в первом цикле после рестарта
    clock.advance(6 * HOUR + 60)
    groups = await restarted.on_verified([opp], clock.now())
    # без закрытия после рестарта маршрут остался бы ACTIVE навсегда и это окно сочли бы хроникой
    assert len(groups) == 1
    await db2.close()  # type: ignore[attr-defined]


async def test_close_missing_short_gap_after_restart_stays_chronic(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opps = [make_opportunity("mexc", "binance", "20", "200", symbol=f"T{i}/USDT") for i in range(50)]
    assert len(await lc.on_verified(opps, clock.now())) == 50
    clock.advance(7 * HOUR)
    await lc.on_verified(opps, clock.now())  # теперь хронические, состояние сохранено
    await db.close()  # type: ignore[attr-defined]
    restarted, db2 = await make_lifecycle(tmp_path)
    await restarted.close_missing(set(), clock.now())  # первый цикл после рестарта: все пропали
    clock.advance(30)  # тот же опрос, секунды спустя — не настоящий разрыв
    assert await restarted.on_verified(opps, clock.now()) == []
    await db2.close()  # type: ignore[attr-defined]


async def test_non_triggering_displayed_member_baseline_never_lowered(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    # net_usd держим стабильным (A всегда крупнее B), чтобы обе оставались в топ-3 на любой сверке
    phase_a_up = [make_opportunity("mexc", "binance", "20", "300"),
                  make_opportunity("gate", "binance", "26", "200")]
    phase_a_down = [make_opportunity("mexc", "binance", "26", "300"),
                    make_opportunity("gate", "binance", "20", "200")]
    assert len(await lc.on_verified(phase_a_up, clock.now())) == 1  # первый алерт: обе новые
    further = 0
    for opps in (phase_a_down, phase_a_up, phase_a_down, phase_a_up):
        clock.advance(60)
        further += len(await lc.on_verified(opps, clock.now()))
    # базу соседа по алерту не занижаем: иначе на смене фазы B (или A) на следующей сверке
    # выглядел бы ростом
    assert further == 1
    await db.close()  # type: ignore[attr-defined]


async def test_status_event_before_reindexing_after_restart_resets_chronic(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opp = make_opportunity("mexc", "binance", "20", "200")
    await lc.on_verified([opp], clock.now())
    clock.advance(6 * HOUR + 60)
    await lc.on_verified([opp], clock.now())  # хронический, состояние сохранено
    await db.close()  # type: ignore[attr-defined]
    restarted, db2 = await make_lifecycle(tmp_path)  # маршрут ещё не в _by_edge
    restarted.on_status_event(
        StatusEvent(kind=EventKind.DEPOSIT_OPENED, exchange="binance", at=clock.now(),
                    currency_id="ONE", network_code="ETH"), clock.now(),
    )
    assert len(await restarted.on_verified([opp], clock.now())) == 1
    await db2.close()  # type: ignore[attr-defined]


# --- close_route тоже отмечает last_seen_at, как и закрытие после рестарта ---


async def test_close_route_stamps_last_seen_so_short_reopen_stays_chronic(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    opp = make_opportunity("mexc", "binance", "20", "200")
    assert len(await lc.on_verified([opp], clock.now())) == 1
    clock.advance(7 * HOUR)  # к моменту рестарта маршрут уже хронический
    await db.close()  # type: ignore[attr-defined]
    restarted, db2 = await make_lifecycle(tmp_path)
    try:
        # первая сверка после рестарта — маршрут убыточен, а не подтверждён заново
        await restarted.on_unprofitable(opp.route.route_key, clock.now())
        clock.advance(10 * 60)  # прибылен снова 10 минут спустя — разрыв короткий, не настоящий простой
        groups = await restarted.on_verified([opp], clock.now())
        # без стемпа last_seen_at короткий разрыв смерили бы от устаревшей отметки и сняли бы хронику
        assert len(groups) == 0
    finally:
        await db2.close()  # type: ignore[attr-defined]


# --- маршрут с постоянным Gate.ERROR не должен возглавлять чужой алерт ---


async def test_top_excludes_member_not_reverified_in_a_while(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    try:
        # оба маршрута верифицированы прямо сейчас — обычный первый алерт группы
        stuck = make_opportunity("mexc", "binance", "20", "200", verified_at=clock.now())
        fresh = make_opportunity("gate", "binance", "30", "300", verified_at=clock.now())
        assert len(await lc.on_verified([stuck, fresh], clock.now())) == 1

        clock.advance(901)  # > cooldown_s(900) и > 2*active_reverify_s(30): окно ре-алерта открыто
        # "stuck" больше не проходит верификацию (например, стакан у mexc падает с Gate.ERROR
        # каждый цикл): его Opportunity в _active остаётся той же, с прежним verified_at. "fresh"
        # продолжает переверифицироваться каждый цикл и передаётся в on_verified с новым verified_at.
        fresh_again = make_opportunity("gate", "binance", "32", "320", verified_at=clock.now())
        groups = await lc.on_verified([fresh_again], clock.now())
        assert len(groups) == 1
        # без фильтра свежести "stuck" всё ещё ACTIVE и не хронический — попал бы в алерт с
        # 15-минутным net
        assert [o.route.buy.listing.exchange for o in groups[0].opportunities] == ["gate"]
    finally:
        await db.close()  # type: ignore[attr-defined]


# --- недоставленный алерт не должен держать cooldown ---


async def test_undelivered_alert_resets_cooldown_so_next_verification_alerts(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    try:
        opp = make_opportunity("mexc", "binance", "20", "200")
        groups = await lc.on_verified([opp], clock.now())
        assert len(groups) == 1
        clock.advance(60)
        assert await lc.on_verified([opp], clock.now()) == []  # cooldown
        await lc.alert_undelivered([o.route.route_key for o in groups[0].opportunities],
                                   clock.now())
        clock.advance(30)
        assert len(await lc.on_verified([opp], clock.now())) == 1
        clock.advance(60)
        await lc.alert_undelivered([opp.route.route_key], clock.now())
    finally:
        await db.close()  # type: ignore[attr-defined]
    restarted, db2 = await make_lifecycle(tmp_path)  # сброс сохранён в SQLite
    try:
        assert len(await restarted.on_verified([opp], clock.now())) == 1
    finally:
        await db2.close()  # type: ignore[attr-defined]


# --- порядок в группе: лучший HIGH-маршрут всегда виден и стоит первым ---


async def test_high_route_heads_the_group_over_a_larger_medium_net(tmp_path: Path) -> None:
    from dataclasses import replace

    from arbmon.alerts.formatter import format_alert
    from arbmon.sources.cex.wallet_status import WalletStatusTracker

    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    try:
        # комиссия вывода неизвестна -> MEDIUM, хотя net больше
        medium = replace(make_opportunity("mexc", "binance", "40", "400", confidence="MEDIUM"),
                         fee_known=False)
        high = make_opportunity("gate", "binance", "20", "200")
        groups = await lc.on_verified([medium, high], clock.now())
        assert len(groups) == 1 and groups[0].confidence == "HIGH"
        assert [o.route.buy.listing.exchange for o in groups[0].opportunities] == ["gate", "mexc"]
        text = format_alert(groups[0], clock.now(), WalletStatusTracker(clock))
        header = text.splitlines()[0]
        assert "HIGH · лучший +20.0% net на $1,000 (+$200)" in header  # цифры HIGH-маршрута
    finally:
        await db.close()  # type: ignore[attr-defined]


async def test_best_high_route_replaces_the_third_medium(tmp_path: Path) -> None:
    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    try:
        mediums = [make_opportunity(ex, "binance", pct, usd, confidence="MEDIUM")
                   for ex, pct, usd in [("mexc", "40", "400"), ("htx", "35", "350"),
                                        ("kucoin", "30", "300")]]
        high = make_opportunity("gate", "binance", "20", "200")
        groups = await lc.on_verified([*mediums, high], clock.now())
        assert len(groups) == 1
        assert [o.route.buy.listing.exchange for o in groups[0].opportunities] == [
            "gate", "mexc", "htx"]
    finally:
        await db.close()  # type: ignore[attr-defined]


async def test_undelivered_alert_gives_the_re_alert_its_watch_line_back(tmp_path: Path) -> None:
    from decimal import Decimal

    from arbmon.core.models import EdgeStatus
    from arbmon.engine.routes import RouteKind
    from arbmon.engine.screener import Candidate
    from tests.helpers_opps import make_route

    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    try:
        cand = Candidate(make_route("mexc", "binance"), RouteKind.WATCH, Decimal(50), Decimal(1),
                         Decimal("1.5"), EdgeStatus.OPEN, EdgeStatus.CLOSED, clock.now())
        since = clock.now()
        await lc.on_watch([cand], clock.now())
        clock.advance(60)
        opp = make_opportunity("mexc", "binance", "20", "200")
        (group,) = await lc.on_verified([opp], clock.now())
        assert group.watch_since == {opp.route.route_key: since}
        clock.advance(60)
        await lc.alert_undelivered([opp.route.route_key], clock.now(), watch_since=group.watch_since)
        clock.advance(30)
        # повтор — та же возможность, которую пользователь не увидел: строка "был в WATCH" остаётся
        (again,) = await lc.on_verified([opp], clock.now())
        assert again.watch_since == {opp.route.route_key: since}
    finally:
        await db.close()  # type: ignore[attr-defined]


async def test_undelivered_alert_does_not_revive_watch_since_of_a_closed_route(
    tmp_path: Path,
) -> None:
    from decimal import Decimal

    from arbmon.core.models import EdgeStatus
    from arbmon.engine.routes import RouteKind
    from arbmon.engine.screener import Candidate
    from tests.helpers_opps import make_route

    clock = FakeClock()
    lc, db = await make_lifecycle(tmp_path)
    try:
        cand = Candidate(make_route("mexc", "binance"), RouteKind.WATCH, Decimal(50), Decimal(1),
                         Decimal("1.5"), EdgeStatus.OPEN, EdgeStatus.CLOSED, clock.now())
        await lc.on_watch([cand], clock.now())
        clock.advance(60)
        opp = make_opportunity("mexc", "binance", "20", "200")
        (group,) = await lc.on_verified([opp], clock.now())
        await lc.on_unprofitable(opp.route.route_key, clock.now())  # маршрут закрылся до сброса
        await lc.alert_undelivered([opp.route.route_key], clock.now(), watch_since=group.watch_since)
        clock.advance(60)
        # новое открытие — уже не тот алерт: WATCH перед ним не было
        (reopened,) = await lc.on_verified([opp], clock.now())
        assert reopened.watch_since == {}
    finally:
        await db.close()  # type: ignore[attr-defined]

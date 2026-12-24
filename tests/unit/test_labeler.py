from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from arbmon.core.clock import FakeClock
from arbmon.core.models import OrderBook
from arbmon.outcomes.labeler import OutcomeLabeler
from arbmon.storage.db import connect, migrate
from arbmon.storage.repositories import AlertRepo
from tests.helpers import make_state, one_row, usdt_row
from tests.helpers_opps import FakeBookSource, make_opportunity

EXCHANGES = {"binance": SimpleNamespace(id="binance")}


async def setup(tmp_path: Path, clock: FakeClock, depth: str = "10000",  # type: ignore[no-untyped-def]
                binance_dep: bool = True):
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = AlertRepo(db)
    alert_id = await repo.insert_alert("binance:ONE/USDT", "alerts", clock.now(), "HIGH")
    # make_opportunity: стоимость $1000, получено 999 токенов, ETA 600 с, ключи с кодом сети "ETH"
    await repo.insert_routes(alert_id, [make_opportunity("mexc", "binance", "20", "200")])
    state = make_state(clock, {"mexc": [usdt_row("mexc"), one_row("mexc")],
                               "binance": [usdt_row("binance"), one_row("binance", dep=binance_dep)]})
    books = FakeBookSource({("binance", "ONE/USDT"): OrderBook(
        "binance", "ONE/USDT", ((D("1.2"), D(depth)),), ((D(2), D(1)),), clock.now())})
    labeler = OutcomeLabeler(repo, state, EXCHANGES, clock, fetch_book=books)
    return db, repo, labeler, alert_id


async def test_label_profitable_at_eta(tmp_path: Path) -> None:
    clock = FakeClock()
    db, repo, labeler, alert_id = await setup(tmp_path, clock)
    try:
        assert await labeler.run_due() == 0  # срок ещё не наступил (ETA 600 с)
        clock.advance(600)
        assert await labeler.run_due() == 1
        row = (await repo.routes_for(alert_id))[0]
        # 999 токенов * 1.2 * (1 - 0.001) = 1197.6012 -> +19.76 % от $1000
        assert row.outcome_label == "✅" and row.outcome_eta_net_pct == D("19.76012")
        assert await labeler.run_due() == 0  # уже размечено; срок 2*ETA ещё не наступил
        clock.advance(600)
        assert await labeler.run_due() == 1  # T+2*ETA фиксирует только net
        assert (await repo.routes_for(alert_id))[0].outcome_2eta_net_pct is not None
        assert await labeler.run_due() == 0
        assert await repo.precision_since(0) == (1, 1)
    finally:
        await db.close()


async def test_label_fails_when_deposit_closed(tmp_path: Path) -> None:
    clock = FakeClock()
    db, repo, labeler, alert_id = await setup(tmp_path, clock, binance_dep=False)
    try:
        clock.advance(600)
        await labeler.run_due()
        assert (await repo.routes_for(alert_id))[0].outcome_label == "❌"
        assert await repo.precision_since(0) == (0, 1)
    finally:
        await db.close()


async def test_thin_book_is_a_miss_and_does_not_stay_due(tmp_path: Path) -> None:
    clock = FakeClock()
    db, repo, labeler, alert_id = await setup(tmp_path, clock, depth="10")
    try:
        clock.advance(1200)
        assert await labeler.run_due() == 1  # стадия ETA: 999 токенов не помещаются в 10
        row = (await repo.routes_for(alert_id))[0]
        assert row.outcome_label == "❌" and row.outcome_eta_net_pct is None
        assert await labeler.run_due() == 1  # стадия 2*ETA сохраняет NaN
        assert await labeler.run_due() == 0
    finally:
        await db.close()


async def test_deleted_undelivered_alert_is_never_labelled_or_counted(tmp_path: Path) -> None:
    # недоставленный алерт пользователь не видел: ни разметка, ни precision не должны его учитывать
    clock = FakeClock()
    db, repo, labeler, alert_id = await setup(tmp_path, clock)
    try:
        kept = await repo.insert_alert("binance:ONE/USDT", "alerts", clock.now(), "HIGH")
        await repo.insert_routes(kept, [make_opportunity("mexc", "binance", "20", "200")])
        await repo.delete_alert(alert_id)
        assert await repo.routes_for(alert_id) == [] and await repo.group_key_for(alert_id) is None
        clock.advance(600)
        assert await labeler.run_due() == 1  # размечен только оставшийся алерт
        assert await repo.precision_since(0) == (1, 1)
        assert len(await repo.routes_for(kept)) == 1
    finally:
        await db.close()

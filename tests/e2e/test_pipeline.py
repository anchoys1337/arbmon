from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from arbmon.alerts.queue import ChatKind, OutgoingMessage
from arbmon.core.clock import FakeClock
from arbmon.core.models import EventKind, StatusEvent
from arbmon.engine.pipeline import Pipeline
from arbmon.recorder.recorder import RecordingSink
from arbmon.storage.db import connect, migrate
from tests.fakes import FakeExchange, coin
from tests.helpers import config


class ListQueue:
    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def put(self, msg: OutgoingMessage) -> None:
        self.messages.append(msg)

    def texts(self, kind: ChatKind) -> list[str]:
        return [m.text for m in self.messages if m.kind is kind]


async def start_pipeline(
    tmp_path: Path, clock: FakeClock, exchanges: dict[str, Any], queue: ListQueue
) -> tuple[Pipeline, aiosqlite.Connection]:
    db = await connect(tmp_path / "arbmon.sqlite3")
    try:
        await migrate(db)
        sink = RecordingSink(tmp_path / "rec", clock, enabled=False)
        pipeline = Pipeline(config(), clock, db, queue, sink, exchanges, wallet_ids=set(exchanges))
        await pipeline.start()
        await pipeline.warm_up()
    except BaseException:
        # сбой start()/warm_up() иначе оставлял бы соединение открытым — незакрытый
        # aiosqlite держит нефоновый поток живым, и pytest виснет вместо честного падения теста
        await db.close()
        raise
    return pipeline, db


async def poll_everything(pipeline: Pipeline) -> None:
    for poller in (*pipeline.wallet_pollers.values(), *pipeline.ticker_pollers.values()):
        await poller.poll_once()


async def poll_except_tickers(pipeline: Pipeline, silent: set[str]) -> None:
    for poller in pipeline.wallet_pollers.values():
        await poller.poll_once()
    for ex_id, ticker_poller in pipeline.ticker_pollers.items():
        if ex_id not in silent:
            await ticker_poller.poll_once()


async def test_deposit_flip_gives_one_grouped_alert_and_restart_stays_quiet(tmp_path: Path) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400", one_dep=False)
    exchanges = {"mexc": mexc, "binance": binance}
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, exchanges, queue)
    try:
        await pipeline.cycle()  # кейс $ONE: +50% gross, но депозит на Binance закрыт
        assert queue.texts(ChatKind.ALERTS) == []
        assert any(t.startswith("👀") for t in queue.texts(ChatKind.EVENTS))

        clock.advance(30)
        binance.set_one(dep=True)
        await poll_everything(pipeline)  # DEPOSIT_OPENED подтверждается уже на первом опросе
        await pipeline.cycle()
        alerts = queue.texts(ChatKind.ALERTS)
        assert len(alerts) == 1
        assert "ONE" in alerts[0] and "binance" in alerts[0] and "WATCH" in alerts[0]
        assert any("ДЕПОЗИТ" in t for t in queue.texts(ChatKind.EVENTS))
        assert len(await pipeline.alerts.routes_for(1)) == 1

        clock.advance(60)
        await poll_everything(pipeline)
        await pipeline.cycle()  # тот же спред внутри cooldown: второго алерта не будет
        assert len(queue.texts(ChatKind.ALERTS)) == 1
    finally:
        await db.close()

    restarted_queue = ListQueue()  # рестарт: состояние берётся из SQLite, повторной отправки нет
    clock.advance(60)
    restarted, db2 = await start_pipeline(tmp_path, clock, exchanges, restarted_queue)
    try:
        await restarted.cycle()
        assert restarted_queue.texts(ChatKind.ALERTS) == []
        assert restarted_queue.texts(ChatKind.EVENTS) == []
    finally:
        await db2.close()


async def test_book_fetch_error_keeps_route_active_without_duplicate_alert(tmp_path: Path) -> None:
    # Gate.ERROR/TRANSFER не должны закрывать активный маршрут — это не "невыгодно",
    # а сбой похода за стаканом или разрыв перевода после скана; решение откладывается
    # до следующего цикла.
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")  # оба плеча открыты сразу
    exchanges = {"mexc": mexc, "binance": binance}
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, exchanges, queue)
    try:
        await pipeline.cycle()  # +50% net сразу: алерт без пляски с депозитом
        assert len(queue.texts(ChatKind.ALERTS)) == 1
        route_key = next(iter(pipeline.lifecycle.active())).route.route_key

        calls = {"n": 0}
        real_fetch = binance.fetch_order_book

        async def flaky_fetch(symbol: str, limit: int | None = None) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return await real_fetch(symbol, limit)

        binance.fetch_order_book = flaky_fetch  # type: ignore[method-assign]

        clock.advance(30)  # переступаем active_reverify_s, чтобы should_verify снова стал True
        await poll_everything(pipeline)  # держим тикеры и статусы кошельков свежими для screener
        await pipeline.cycle()  # поход в стакан падает -> Gate.ERROR: lifecycle не трогаем
        assert len(queue.texts(ChatKind.ALERTS)) == 1
        assert route_key in {o.route.route_key for o in pipeline.lifecycle.active()}

        clock.advance(30)
        await poll_everything(pipeline)
        await pipeline.cycle()  # стакан снова отвечает: маршрут проверен, роста нет — новый алерт не шлём
        assert len(queue.texts(ChatKind.ALERTS)) == 1
        assert route_key in {o.route.route_key for o in pipeline.lifecycle.active()}
    finally:
        await db.close()


async def test_status_event_rearms_verifier_after_net_rejection(tmp_path: Path) -> None:
    # on_events должен переигрывать негативный кэш верификатора сразу, а не через negative_cache_s
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    # +5.4% gross проходит gate 4, но net ниже требуемых ~8.34% после комиссий и волатильности: Gate.NET
    binance = FakeExchange("binance", bid="0.01075", ask="0.0400")
    exchanges = {"mexc": mexc, "binance": binance}
    pipeline, db = await start_pipeline(tmp_path, clock, exchanges, ListQueue())
    try:
        await pipeline.cycle()
        cand = next(iter(pipeline._last_live.values()))
        # подтверждаем саму предпосылку — маршрут действительно отклонён по Gate.NET,
        # а не, скажем, никогда не дошёл до verify() из-за постороннего гейта
        assert pipeline.verifier.counter.snapshot().get("net") == 1
        assert not pipeline.verifier.should_verify(cand)  # негативный кэш: рано, gross не вырос

        event = StatusEvent(kind=EventKind.DEPOSIT_DEGRADED, exchange=cand.route.sell.key.exchange,
                            at=clock.now(), currency_id=cand.route.sell.key.currency_id,
                            network_code=cand.route.sell.key.network_code)
        await pipeline.on_events([event])
        assert pipeline.verifier.should_verify(cand)  # переигран сразу, не дожидаясь negative_cache_s
    finally:
        await db.close()


async def test_markets_retry_after_failed_warm_up_refresh(tmp_path: Path) -> None:
    # неудачный load_markets во время warm_up не должен оставлять биржу
    # без листингов на markets_min (30 мин) — задача markets-цикла обязана повторить попытку сразу
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    exchanges = {"mexc": mexc, "binance": binance}

    calls = {"n": 0}
    real_load_markets = binance.load_markets

    async def flaky_load_markets(reload: bool = False) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real_load_markets(reload)

    binance.load_markets = flaky_load_markets  # type: ignore[method-assign]

    pipeline, db = await start_pipeline(tmp_path, clock, exchanges, ListQueue())
    try:
        assert "binance" not in pipeline.state.listings  # warm_up споткнулся на первой попытке

        tasks: dict[str, Callable[[], Awaitable[None]]] = {}
        pipeline.install(lambda name, factory: tasks.__setitem__(name, factory))
        # без фикса задача спала бы markets_min(30 мин, реальный asyncio.sleep) перед первой
        # попыткой; с фиксом — обновление рынков происходит сразу же, до первого сна цикла every()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(tasks["markets:binance"](), timeout=0.2)
        assert "ONE/USDT" in pipeline.state.listings["binance"]
    finally:
        await db.close()


async def test_events_during_warm_up_after_restart_are_not_lost(tmp_path: Path) -> None:
    # warm_up рестарта эмитит during_downtime-события ещё до первого cycle(),
    # когда релевантность пуста — событие должно быть буферизовано и адресовано после первого cycle()
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400", one_dep=False)
    exchanges = {"mexc": mexc, "binance": binance}
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, exchanges, queue)
    try:
        await pipeline.cycle()  # WATCH: gross +50%, но депозит Binance закрыт
        assert any(t.startswith("👀") for t in queue.texts(ChatKind.EVENTS))
    finally:
        await db.close()

    binance.set_one(dep=True)  # статус сменился, пока бот лежал — до перезапуска
    restarted_queue = ListQueue()
    clock.advance(60)
    restarted, db2 = await start_pipeline(tmp_path, clock, exchanges, restarted_queue)
    try:
        # DEPOSIT_OPENED пришёл во время warm_up этого рестарта, ещё до первого cycle(): без
        # буфера и окна релевантности адресовать событие было некому (_relevant тогда пуст),
        # и оно потерялось бы навсегда, а не просто задержалось
        await restarted.cycle()
        events_texts = restarted_queue.texts(ChatKind.EVENTS)
        assert any("ДЕПОЗИТ" in t and "пока бот лежал" in t for t in events_texts)
        assert len(restarted_queue.texts(ChatKind.ALERTS)) == 1
    finally:
        await db2.close()


async def test_source_ages_tracks_last_completed_cycle(tmp_path: Path) -> None:
    # source_ages должен показывать возраст последнего завершённого cycle(),
    # чтобы health_check предупреждал админа, если скрининг молча остановился
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    exchanges = {"mexc": mexc, "binance": binance}
    pipeline, db = await start_pipeline(tmp_path, clock, exchanges, ListQueue())
    try:
        clock.advance(45)
        assert pipeline.source_ages(clock.now())["screener"] == 45.0  # цикла ещё не было — от старта
        await pipeline.cycle()
        assert pipeline.source_ages(clock.now())["screener"] == 0.0  # только что завершился
    finally:
        await db.close()


async def test_dropped_alert_lets_the_next_cycle_alert_again(tmp_path: Path) -> None:
    # Telegram так и не принял алерт: его cooldown не должен глушить следующую сверку
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        await pipeline.cycle()
        sent = [m for m in queue.messages if m.kind is ChatKind.ALERTS]
        assert len(sent) == 1 and sent[0].on_dropped is not None
        clock.advance(30)
        await poll_everything(pipeline)
        await pipeline.cycle()
        assert len(queue.texts(ChatKind.ALERTS)) == 1  # cooldown держит повтор

        await sent[0].on_dropped()  # очередь сдалась: TTL или постоянная ошибка
        clock.advance(30)
        await poll_everything(pipeline)
        await pipeline.cycle()
        assert len(queue.texts(ChatKind.ALERTS)) == 2
    finally:
        await db.close()


# --- техработы и провалы данных не должны превращаться в шторм алертов ---


async def make_chronic(pipeline: Pipeline, clock: FakeClock, queue: ListQueue) -> str:
    await pipeline.cycle()  # первый алерт: маршрут mexc -> binance ACTIVE
    assert len(queue.texts(ChatKind.ALERTS)) == 1
    route_key = next(iter(pipeline.lifecycle.active())).route.route_key
    clock.advance(6 * 3600 + 60)
    await poll_everything(pipeline)
    await pipeline.cycle()  # тот же спред спустя 6 ч без событий: хронический, без алерта
    assert len(queue.texts(ChatKind.ALERTS)) == 1
    assert pipeline.lifecycle.counter.snapshot().get("chronic") == 1
    return route_key


def active_keys(pipeline: Pipeline) -> set[str]:
    return {o.route.route_key for o in pipeline.lifecycle.active()}


async def test_mass_flip_freezes_a_chronic_route_without_watch_notes_or_realert(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    # ещё 60 сетей без рынков: у binance набирается >= 50 ключей, массовый флип возможен
    binance.currencies.extend(coin(f"FILL{i}", "0x" + f"{i + 1:040x}") for i in range(60))
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        route_key = await make_chronic(pipeline, clock, queue)
        for c in binance.currencies[2:22]:  # техработы: 20 из 62 сетей сменились за один опрос
            c["networkList"][0]["depositEnable"] = False
        clock.advance(30)
        await poll_everything(pipeline)
        await pipeline.cycle()
        assert pipeline.tracker.is_unstable("binance")
        assert any(t.startswith("🛠 binance") for t in queue.texts(ChatKind.ADMIN))
        assert not any(t.startswith("👀") for t in queue.texts(ChatKind.EVENTS))
        assert route_key in active_keys(pipeline)  # заморожен, а не закрыт

        for _ in range(2):  # два стабильных опроса снимают нестабильность
            clock.advance(30)
            await poll_everything(pipeline)
            await pipeline.cycle()
        assert not pipeline.tracker.is_unstable("binance")
        assert not any(t.startswith("👀") for t in queue.texts(ChatKind.EVENTS))
        assert len(queue.texts(ChatKind.ALERTS)) == 1  # хронический спред не ожил от техработ
        assert route_key in active_keys(pipeline)
        # маршрут снова прошёл сверку и был подавлен как хронический, а не просто не проверялся
        assert pipeline.lifecycle.counter.snapshot().get("chronic") == 2
    finally:
        await db.close()


async def test_ticker_outage_on_the_sell_exchange_does_not_realert_a_chronic_route(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        route_key = await make_chronic(pipeline, clock, queue)
        clock.advance(60)
        await poll_except_tickers(pipeline, {"binance"})
        await pipeline.cycle()  # тикеры binance устарели: маршрут заморожен, не закрыт
        assert route_key in active_keys(pipeline)
        clock.advance(2 * 3600)
        await poll_except_tickers(pipeline, {"binance"})
        await pipeline.cycle()
        clock.advance(30)
        await poll_everything(pipeline)  # данные вернулись через 2 ч
        await pipeline.cycle()
        assert len(queue.texts(ChatKind.ALERTS)) == 1
        assert not any(t.startswith("👀") for t in queue.texts(ChatKind.EVENTS))
        assert pipeline.lifecycle.counter.snapshot().get("chronic") == 2  # сверен и подавлен
    finally:
        await db.close()


async def test_relevance_older_than_its_window_is_pruned(tmp_path: Path) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance},
                                        ListQueue())
    try:
        await pipeline.cycle()
        assert len(pipeline._relevant_since) == 2  # оба ребра живого маршрута
        clock.advance(601)
        await poll_except_tickers(pipeline, {"mexc", "binance"})  # цены устарели, маршрута нет
        await pipeline.cycle()
        assert pipeline._relevant_since == {}
    finally:
        await db.close()


async def test_slow_order_book_does_not_stall_the_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # таймаут стакана уменьшен со штатных 5 с, чтобы тест шёл доли секунды; сон биржи — 10 с
    monkeypatch.setattr("arbmon.engine.verifier._BOOK_TIMEOUT_S", 0.1)
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    fetches = {"n": 0}

    async def slow_book(symbol: str, limit: int | None = None) -> dict[str, Any]:
        fetches["n"] += 1
        await asyncio.sleep(10)
        return binance.book

    binance.fetch_order_book = slow_book  # type: ignore[method-assign]
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        for _ in range(3):
            started = time.monotonic()
            await pipeline.cycle()
            assert time.monotonic() - started < 2  # круг длится таймаут стакана, а не сон биржи
            clock.advance(30)
            await poll_everything(pipeline)
        assert fetches["n"] == 3
        await pipeline.cycle()  # три ошибки подряд: binance пропускается без похода за стаканом
        assert fetches["n"] == 3
        assert queue.texts(ChatKind.ALERTS) == []
    finally:
        await db.close()


async def test_recheck_shows_routes_with_their_confidence(tmp_path: Path) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        await pipeline.cycle()
        assert len(queue.texts(ChatKind.ALERTS)) == 1
        text = await pipeline.recheck(1)
        assert text.startswith("🔄 пересчёт") and "HIGH · лучший" in text
        assert any(line.startswith("1) ") and line.endswith("· HIGH") for line in text.splitlines())
    finally:
        await db.close()


async def test_watch_notes_are_mergeable_events_without_buttons(tmp_path: Path) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400", one_dep=False)
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        await pipeline.cycle()
        notes = [m for m in queue.messages if m.text.startswith("👀")]
        assert len(notes) == 1
        # при заторе склеиваются с другими событиями: ни кнопок, ни колбэков у них нет
        assert notes[0].mergeable and notes[0].keyboard is None and notes[0].on_sent is None
    finally:
        await db.close()


async def test_unparsable_wallet_snapshot_warns_admin_once_per_hour(tmp_path: Path) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)

    def notices() -> list[str]:
        return [t for t in queue.texts(ChatKind.ADMIN) if t.startswith("⚠️ binance") and "разобр" in t]

    try:
        binance.currencies = []  # пустой ответ — не сбой разбора
        await pipeline.wallet_pollers["binance"].poll_once()
        assert notices() == []
        binance.currencies = [{"networkList": [{}]}]  # биржа сменила поля: ни одной строки
        await pipeline.wallet_pollers["binance"].poll_once()
        assert len(notices()) == 1
        clock.advance(600)
        await pipeline.wallet_pollers["binance"].poll_once()
        assert len(notices()) == 1  # не чаще раза в час на биржу
        clock.advance(3000)
        await pipeline.wallet_pollers["binance"].poll_once()
        assert len(notices()) == 2
    finally:
        await db.close()


def count_wallet_polls(binance: FakeExchange, fail_first: bool) -> dict[str, int]:
    polls = {"n": 0}
    real = binance.sapi_get_capital_config_getall

    async def counting(params: dict[str, Any]) -> Any:
        polls["n"] += 1
        if fail_first and polls["n"] == 1:
            raise RuntimeError("boom")
        return await real(params)

    binance.sapi_get_capital_config_getall = counting  # type: ignore[method-assign]
    return polls


async def run_wallet_task_briefly(pipeline: Pipeline) -> None:
    tasks: dict[str, Callable[[], Awaitable[None]]] = {}
    pipeline.install(lambda name, factory: tasks.__setitem__(name, factory))
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(tasks["wallet:binance"](), timeout=0.2)


async def test_wallet_loop_waits_an_interval_after_a_good_warm_up_poll(tmp_path: Path) -> None:
    # иначе два опроса с разницей в секунды "подтвердили" бы закрытие после рестарта
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    polls = count_wallet_polls(binance, fail_first=False)
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance},
                                        ListQueue())
    try:
        assert polls["n"] == 1  # прогрев
        await run_wallet_task_briefly(pipeline)
        assert polls["n"] == 1  # следующий опрос — через wallet_s, не сразу
    finally:
        await db.close()


async def test_wallet_loop_polls_at_once_after_a_failed_warm_up_poll(tmp_path: Path) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400")
    polls = count_wallet_polls(binance, fail_first=True)
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance},
                                        ListQueue())
    try:
        assert polls["n"] == 1  # прогрев не удался
        await run_wallet_task_briefly(pipeline)
        assert polls["n"] == 2  # повтор сразу, без паузы в wallet_s
    finally:
        await db.close()


def alert_id_of(msg: OutgoingMessage) -> int:
    assert msg.keyboard is not None
    data = msg.keyboard.inline_keyboard[0][0].callback_data
    assert data is not None and data.startswith("rc:")
    return int(data.split(":")[1])


async def test_undelivered_alert_is_forgotten_and_the_re_alert_keeps_its_watch_line(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    mexc = FakeExchange("mexc", bid="0.0100", ask="0.0102", depth="400000")
    binance = FakeExchange("binance", bid="0.0153", ask="0.0400", one_dep=False)
    queue = ListQueue()
    pipeline, db = await start_pipeline(tmp_path, clock, {"mexc": mexc, "binance": binance}, queue)
    try:
        await pipeline.cycle()  # депозит на Binance закрыт: WATCH
        clock.advance(30)
        binance.set_one(dep=True)
        await poll_everything(pipeline)
        await pipeline.cycle()
        (first,) = [m for m in queue.messages if m.kind is ChatKind.ALERTS]
        first_id = alert_id_of(first)
        watch_line = next(line for line in first.text.splitlines() if "был в WATCH с" in line)
        assert len(await pipeline.alerts.routes_for(first_id)) == 1

        assert first.on_dropped is not None
        await first.on_dropped()  # очередь сдалась: пользователь этот алерт не видел
        assert await pipeline.alerts.routes_for(first_id) == []
        assert await pipeline.alerts.group_key_for(first_id) is None

        clock.advance(30)
        await poll_everything(pipeline)
        await pipeline.cycle()
        alerts = [m for m in queue.messages if m.kind is ChatKind.ALERTS]
        assert len(alerts) == 2 and watch_line in alerts[1].text
        second_id = alert_id_of(alerts[1])
        assert second_id != first_id and len(await pipeline.alerts.routes_for(second_id)) == 1
        due = await pipeline.alerts.due_outcomes(clock.now() + 10**6)
        assert {r.alert_id for r in due} == {second_id}  # разметка увидит только доставляемый
    finally:
        await db.close()

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from html import escape
from typing import Any, Protocol

import aiosqlite
import structlog

from arbmon.alerts.formatter import (
    alert_keyboard,
    event_target,
    format_alert,
    format_event,
    format_watch,
)
from arbmon.alerts.queue import ChatKind, OutgoingMessage
from arbmon.config import AppConfig
from arbmon.core.clock import Clock
from arbmon.core.models import EventKind, NetworkKey, StatusEvent
from arbmon.core.supervisor import every
from arbmon.engine.filters import Gate
from arbmon.engine.identity_watch import IdentityWatch
from arbmon.engine.lifecycle import AlertGroup, Lifecycle, top_routes
from arbmon.engine.screener import Candidate, Screener
from arbmon.engine.state import MarketState
from arbmon.engine.verifier import BookFetcher, Opportunity, Verifier
from arbmon.logs import redact_error
from arbmon.ops.check import check_report, matching_routes, net_lines
from arbmon.ops.digest import build_digest
from arbmon.outcomes.labeler import OutcomeLabeler
from arbmon.recorder.recorder import RecordingSink
from arbmon.sources.cex.orderbook import fetch_order_book
from arbmon.sources.cex.pollers import MarketsRefresher, TickerPoller, WalletPoller, restore_tracker
from arbmon.sources.cex.wallet_status import WalletStatusTracker
from arbmon.storage.repositories import (
    AlertRepo,
    ListingRepo,
    MuteRepo,
    NetworkStateRepo,
    RouteStateRepo,
)

_MAX_VERIFY_PER_CYCLE = 24  # книги ордеров ограничены по частоте запросов: сначала лучший gross, остальное — в следующем цикле
_PRECISION_WINDOW_S = 86_400.0  # spec §6.7: дайджест показывает precision за последние сутки
_HEALTH_EVERY_S = 30.0
_RELEVANCE_WINDOW_S = 600.0  # релевантен ключ, замеченный LIVE/WATCH за последние 10 мин
_PARSE_NOTICE_EVERY_S = 3600.0

TaskAdder = Callable[[str, Callable[[], Awaitable[None]]], None]


class MessageSink(Protocol):
    def put(self, msg: OutgoingMessage) -> None: ...


def _loop(
    interval_s: float, fn: Callable[[], Awaitable[object]], *, delay_first: bool = False
) -> Callable[[], Awaitable[None]]:
    async def tick() -> None:
        await fn()

    async def run() -> None:
        if delay_first:
            await asyncio.sleep(interval_s)
        await every(interval_s, tick)

    return run


class Pipeline:
    def __init__(
        self,
        config: AppConfig,
        clock: Clock,
        db: aiosqlite.Connection,
        queue: MessageSink,
        sink: RecordingSink,
        exchanges: Mapping[str, Any],
        *,
        wallet_ids: set[str],
        fetch_book: BookFetcher = fetch_order_book,
    ) -> None:
        t = config.thresholds
        self._config = config
        self._t = t
        self._clock = clock
        self._queue = queue
        self._exchanges = exchanges
        self._wallet_ids = wallet_ids & set(exchanges)
        self.tracker = WalletStatusTracker(
            clock, confirm_polls=t.flap_confirm_polls, mass_flip_pct=t.mass_flip_pct,
            mass_flip_min_keys=t.mass_flip_min_keys, unreliable_pct=t.unreliable_flag_pct,
        )
        self.state = MarketState(config, self.tracker)
        self._net_repo = NetworkStateRepo(db)
        self.alerts = AlertRepo(db)
        self.mutes = MuteRepo(db)
        self.lifecycle = Lifecycle(t, RouteStateRepo(db), self.mutes)
        self.screener = Screener(self.state, t)
        self.verifier = Verifier(self.state, exchanges, config, clock, fetch_book=fetch_book)
        self.labeler = OutcomeLabeler(self.alerts, self.state, exchanges, clock,
                                      fetch_book=fetch_book)
        self.identity = IdentityWatch(self.state)
        listing_repo = ListingRepo(db)
        self.wallet_pollers = {
            ex_id: WalletPoller(ex, self.tracker, self._net_repo, sink, clock,
                                on_events=self.on_events, on_rows=self.state.update_rows,
                                on_polled=self.state.mark_wallet_polled,
                                on_parse_failed=self._on_parse_failed)
            for ex_id, ex in exchanges.items() if ex_id in self._wallet_ids
        }
        self.ticker_pollers = {
            ex_id: TickerPoller(ex, clock, sink, on_tickers=self._on_tickers,
                                on_new_symbols=self._on_new_symbols)
            for ex_id, ex in exchanges.items()
        }
        self.refreshers = {
            ex_id: MarketsRefresher(ex, clock, listing_repo, config.unit_overrides.get(ex_id, {}),
                                    on_listings=self.state.update_listings,
                                    on_events=self.on_events)
            for ex_id, ex in exchanges.items()
        }
        self._wake = asyncio.Event()
        self._started_at = clock.now()
        self._tickers_at: dict[str, float] = {}
        self._last_live: dict[str, Candidate] = {}
        # relevance = ключи LIVE/WATCH за последние _RELEVANCE_WINDOW_S: один
        # неудачный скан из-за свежести не должен мгновенно лишать маршрут его событий
        self._relevant_since: dict[NetworkKey, float] = {}
        self._scan_gates: dict[str, int] = {}
        self._silent: set[str] = set()
        self._last_cycle_at = self._started_at  # для source_ages()["screener"] до первого cycle()
        self._cycled_once = False
        self._pending_events: list[StatusEvent] = []  # события до первого cycle()
        self._markets_ok: dict[str, bool] = {}  # последняя попытка refresh() по бирже
        self._wallet_ok: dict[str, bool] = {}  # последний опрос кошельков по бирже удался
        self._parse_noticed_at: dict[str, float] = {}
        self._log = structlog.get_logger().bind(component="pipeline")

    # --- жизненный цикл сервиса ---------------------------------------------------------

    async def start(self) -> None:
        await restore_tracker(self.tracker, self._net_repo, self._clock.now())
        await self.mutes.load()
        await self.lifecycle.load()
        no_keys = sorted(set(self._exchanges) - self._wallet_ids)
        if no_keys:
            self._queue.put(OutgoingMessage(ChatKind.ADMIN, (
                f"⚠️ нет ключей для статусов кошельков: {', '.join(no_keys)}. "
                "Маршруты через эти биржи не проверяются.")))

    async def warm_up(self) -> None:
        """Один проход по всем источникам, чтобы у первого цикла уже были данные."""

        async def one(ex_id: str) -> None:
            await self.refreshers[ex_id].refresh()
            self._markets_ok[ex_id] = True
            if ex_id in self.wallet_pollers:
                await self.wallet_pollers[ex_id].poll_once()
                self._wallet_ok[ex_id] = True
            await self.ticker_pollers[ex_id].poll_once()

        results = await asyncio.gather(*(one(i) for i in self._exchanges), return_exceptions=True)
        for ex_id, res in zip(self._exchanges, results, strict=True):
            if isinstance(res, BaseException):
                # redact_error, а не repr(): исключение ccxt может нести URL с сигнатурой запроса
                self._log.error("warm_up_failed", exchange=ex_id, error=redact_error(res))
                self._queue.put(OutgoingMessage(
                    ChatKind.ADMIN, f"⚠️ {ex_id}: стартовый опрос не удался ({type(res).__name__})"))

    def _markets_loop(self, ex_id: str) -> Callable[[], Awaitable[None]]:
        interval_s = self._config.poll.markets_min * 60

        async def refresh_and_mark() -> None:
            try:
                await self.refreshers[ex_id].refresh()
            except Exception:
                self._markets_ok[ex_id] = False
                raise
            self._markets_ok[ex_id] = True

        async def run() -> None:
            # если последняя попытка (warm_up или сам этот цикл) не удалась,
            # не ждём markets_min — supervise и так уже применил свой backoff после сбоя
            if self._markets_ok.get(ex_id, False):
                await asyncio.sleep(interval_s)
            await every(interval_s, refresh_and_mark)

        return run

    def _wallet_loop(self, ex_id: str) -> Callable[[], Awaitable[None]]:
        interval_s = self._config.poll.wallet_s
        poller = self.wallet_pollers[ex_id]

        async def poll_and_mark() -> None:
            try:
                await poller.poll_once()
            except Exception:
                self._wallet_ok[ex_id] = False
                raise
            self._wallet_ok[ex_id] = True

        async def run() -> None:
            # после удачного опроса (прогрев после рестарта) следующий — через полный интервал: два
            # опроса с разницей в секунды иначе "подтвердили" бы флип без паузы между ними
            if self._wallet_ok.get(ex_id, False):
                await asyncio.sleep(interval_s)
            await every(interval_s, poll_and_mark)

        return run

    def install(self, add_task: TaskAdder) -> None:
        poll = self._config.poll
        for ex_id in self._exchanges:
            add_task(f"markets:{ex_id}", self._markets_loop(ex_id))
            add_task(f"tickers:{ex_id}", _loop(poll.tickers_s, self.ticker_pollers[ex_id].poll_once))
            if ex_id in self.wallet_pollers:
                add_task(f"wallet:{ex_id}", self._wallet_loop(ex_id))
        add_task("screener", self.screener_loop)
        add_task("labeler", _loop(poll.labeler_s, self.labeler.run_due))
        add_task("digest", _loop(self._t.digest_every_h * 3600, self.send_digest, delay_first=True))
        add_task("health", _loop(_HEALTH_EVERY_S, self.health_check, delay_first=True))

    async def close(self) -> None:
        await asyncio.gather(*(ex.close() for ex in self._exchanges.values()),
                             return_exceptions=True)

    # --- колбэки данных -------------------------------------------------------------------

    def _on_tickers(self, exchange: str, tickers: Mapping[str, Mapping[str, Any]], now: float) -> None:
        self.state.update_tickers(exchange, tickers, now)
        self._tickers_at[exchange] = now

    def _on_parse_failed(self, exchange: str) -> None:
        # сломанный маппинг парсера иначе виден только в журнале, а сети биржи молча уходят в UNKNOWN
        mono = self._clock.monotonic()
        last = self._parse_noticed_at.get(exchange)
        if last is not None and mono - last < _PARSE_NOTICE_EVERY_S:
            return
        self._parse_noticed_at[exchange] = mono
        self._queue.put(OutgoingMessage(ChatKind.ADMIN, (
            f"⚠️ {escape(exchange)}: ответ со статусами кошельков не разобран ни в одну сеть — "
            "похоже, биржа сменила формат API (в журнале: currency_parse_failed_all)")))

    async def _on_new_symbols(self, exchange: str, symbols: set[str]) -> None:
        # Тикер без листинга — это свежий рынок: подгружаем сейчас, а не через 30 минут.
        await self.refreshers[exchange].refresh()

    def _relevant_now(self, now: float) -> set[NetworkKey]:
        return {k for k, last_seen in self._relevant_since.items()
                if now - last_seen <= _RELEVANCE_WINDOW_S}

    def _route_event(self, ev: StatusEvent, now: float) -> None:
        relevant = self._relevant_now(now)
        text = format_event(ev)
        target = event_target(ev, relevant)
        if target is not None:
            self._queue.put(OutgoingMessage(target, text, mergeable=target is ChatKind.EVENTS))
        if ev.kind is EventKind.CONTRACT_CHANGED and ev.key in relevant:
            self._queue.put(OutgoingMessage(ChatKind.EVENTS, text))

    def _route_buffered_events(self, now: float) -> None:
        pending, self._pending_events = self._pending_events, []
        for ev in pending:
            self._route_event(ev, now)

    async def on_events(self, events: list[StatusEvent]) -> None:
        now = self._clock.now()
        for ev in events:
            self.lifecycle.on_status_event(ev, now)
        if self._cycled_once:
            for ev in events:
                self._route_event(ev, now)
        else:
            # до первого cycle() релевантность ещё не посчитана (пуста) —
            # адресация подождёт первого cycle(), но остальные эффекты применяются как обычно
            self._pending_events.extend(events)
        # переигрываем негативный кэш верификатора: статус мог смениться раньше обычного интервала
        # реверификации, и маршрут не должен ждать его окончания (spec §3.2)
        self.verifier.invalidate_edges({ev.key for ev in events if ev.key is not None})
        self._wake.set()  # флип может открыть маршрут прямо сейчас: не ждать следующего тика

    # --- проход screener -> verifier -> lifecycle ------------------------------------------

    async def screener_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._config.poll.screener_s)
            except TimeoutError:
                pass
            self._wake.clear()
            await self.cycle()

    async def cycle(self) -> None:
        now = self._clock.now()
        live, watch = self.screener.scan(now)
        self._scan_gates = self.screener.counter.snapshot()
        self._last_live = {c.route.route_key: c for c in live}
        # relevance = замечен LIVE/WATCH за окно, а не только в этом скане:
        # маршрут, выпавший из одного скана по свежести, не должен тут же терять свои события
        for c in (*live, *watch):
            for k in (c.route.buy.key, c.route.sell.key):
                self._relevant_since[k] = now
        # за окном релевантности запись уже ничего не решает, а ключи копились бы вечно
        self._relevant_since = {k: t for k, t in self._relevant_since.items()
                                if now - t <= _RELEVANCE_WINDOW_S}
        if not self._cycled_once:
            self._cycled_once = True
            self._route_buffered_events(now)
        for notice in self.screener.drain_notices():
            self._queue.put(OutgoingMessage(ChatKind.ADMIN, escape(notice)))
        # замороженный маршрут (техработы, устаревшие данные) не закрываем: закрытие и reopen через
        # час сбросили бы хронику, и после восстановления пришёл бы шторм повторных алертов
        await self.lifecycle.close_missing(set(self._last_live) | self.screener.frozen, now)
        todo = [c for c in live if self.verifier.should_verify(c)][:_MAX_VERIFY_PER_CYCLE]
        opps = await self._verify(todo, now)
        for group in await self.lifecycle.on_verified(opps, now):
            await self._send_alert(group, now)
        for cand in await self.lifecycle.on_watch(watch, now):
            # без кнопок и колбэков: при заторе заметку можно склеить с другими событиями
            self._queue.put(OutgoingMessage(ChatKind.EVENTS, format_watch(cand), mergeable=True))
        self._last_cycle_at = now  # health: возраст последнего успешно завершённого cycle()

    async def _verify(self, cands: Sequence[Candidate], now: float) -> list[Opportunity]:
        sem = asyncio.Semaphore(self._config.poll.verifier_workers)

        async def one(c: Candidate) -> Opportunity | Gate:
            async with sem:
                return await self.verifier.verify(c, now)

        results = await asyncio.gather(*(one(c) for c in cands))
        opps: list[Opportunity] = []
        for cand, result in zip(cands, results, strict=True):
            if isinstance(result, Gate):
                if result is Gate.NET:
                    await self.lifecycle.on_unprofitable(cand.route.route_key, now)
                # Gate.ERROR/TRANSFER — это не "невыгодно": таймаут стакана или перевод, изменившийся
                # после скана, не должны закрывать маршрут; решение откладывается до следующего скана
            else:
                opps.append(result)
        return opps

    async def _send_alert(self, group: AlertGroup, now: float) -> None:
        alert_id = await self.alerts.insert_alert(group.group_key, ChatKind.ALERTS.value, now,
                                                  group.confidence)
        await self.alerts.insert_routes(alert_id, group.opportunities)
        text = format_alert(group, now, self.tracker)
        self._queue.put(OutgoingMessage(ChatKind.ALERTS, text, alert_keyboard(alert_id),
                                        on_sent=self._remember(alert_id),
                                        on_dropped=self._undelivered(alert_id, group)))

    def _remember(self, alert_id: int) -> Callable[[int], Awaitable[None]]:
        async def on_sent(message_id: int) -> None:
            await self.alerts.set_message_id(alert_id, message_id)

        return on_sent

    def _undelivered(self, alert_id: int, group: AlertGroup) -> Callable[[], Awaitable[None]]:
        route_keys = [o.route.route_key for o in group.opportunities]

        async def on_dropped() -> None:
            await self.lifecycle.alert_undelivered(route_keys, self._clock.now(),
                                                   watch_since=group.watch_since)
            await self.alerts.delete_alert(alert_id)

        return on_dropped

    # --- здоровье ---------------------------------------------------------------------------

    def source_ages(self, now: float) -> dict[str, float]:
        ages = {f"{ex} tickers": now - self._tickers_at.get(ex, self._started_at)
                for ex in self._exchanges}
        ages |= {f"{ex} wallets": now - self.state.wallet_polled_at.get(ex, self._started_at)
                 for ex in self._wallet_ids}
        # если скрининг молча остановился (упавшая задача, зависший cycle), health_check
        # должен предупредить админа так же, как о молчащей бирже
        ages["screener"] = now - self._last_cycle_at
        return ages

    async def health_check(self) -> None:
        now = self._clock.now()
        for source, age in sorted(self.source_ages(now).items()):
            silent = age > self._t.source_silent_alert_s
            if silent and source not in self._silent:
                self._silent.add(source)
                self._queue.put(OutgoingMessage(ChatKind.ADMIN, f"⚠️ {source}: нет данных {age:.0f} с"))
            elif not silent and source in self._silent:
                self._silent.discard(source)
                self._queue.put(OutgoingMessage(ChatKind.ADMIN, f"✅ {source}: данные снова идут"))
        for text in self.identity.check():
            self._queue.put(OutgoingMessage(ChatKind.ADMIN, text))

    async def digest_text(self, *, reset: bool) -> str:
        now = self._clock.now()
        precision = await self.alerts.precision_since(now - _PRECISION_WINDOW_S)
        verify = (self.verifier.counter.snapshot_and_reset() if reset
                  else self.verifier.counter.snapshot())
        life = (self.lifecycle.counter.snapshot_and_reset() if reset
                else self.lifecycle.counter.snapshot())
        return build_digest(self._scan_gates, verify, life, precision, self.source_ages(now),
                            self._t.source_silent_alert_s)

    async def send_digest(self) -> None:
        self._queue.put(OutgoingMessage(ChatKind.ADMIN, await self.digest_text(reset=True)))

    # --- BotServices ----------------------------------------------------------------------

    async def recheck(self, alert_id: int) -> str:
        group_key = await self.alerts.group_key_for(alert_id)
        if group_key is None:
            return "алерт не найден"
        now = self._clock.now()
        cands = [c for c in self._last_live.values() if c.route.group_key == group_key]
        if not cands:
            return f"❌ {escape(group_key)}: спреда нет в последнем скане"
        opps = await self._verify(cands[:_MAX_VERIFY_PER_CYCLE], now)
        if not opps:
            return f"❌ {escape(group_key)}: по свежим стаканам профита нет"
        # тот же отбор и порядок, что у алерта: иначе пересчёт возглавил бы MEDIUM-маршрут
        group = AlertGroup(group_key, tuple(top_routes(opps)), {})
        return "🔄 пересчёт\n" + format_alert(group, now, self.tracker)

    async def mute_alert(self, alert_id: int, hours: int) -> str:
        group_key = await self.alerts.group_key_for(alert_id)
        if group_key is None:
            return "алерт не найден"
        await self.mutes.mute(f"group:{group_key}", self._clock.now() + hours * 3600)
        return f"🔇 {escape(group_key)} заглушён на {hours} ч"

    async def feedback(self, alert_id: int, ok: bool) -> str:
        await self.alerts.set_feedback(alert_id, ok)
        return "записал ✅" if ok else "записал ❌"

    async def mute_symbol(self, symbol: str, hours: int) -> str:
        await self.mutes.mute(f"base:{symbol}", self._clock.now() + hours * 3600)
        return f"🔇 {escape(symbol)} заглушён на {hours} ч на всех биржах"

    async def check(self, arg: str) -> str:
        now = self._clock.now()
        nets = await net_lines(self.state, self.verifier, matching_routes(self.state, arg), now,
                               self._t.min_net_usd)
        return check_report(self.state, arg, now, nets)

    async def digest(self) -> str:
        return await self.digest_text(reset=False)

    async def status(self) -> str:
        now = self._clock.now()
        ages = self.source_ages(now)
        lines = [f"📟 работает {(now - self._started_at) / 3600:.1f} ч · активных маршрутов "
                 f"{len(self.lifecycle.active())} · в карантине {len(self.state.quarantine)}"]
        for ex in sorted(self._exchanges):
            wallets = f"{ages[f'{ex} wallets']:.0f} с" if ex in self._wallet_ids else "нет ключей"
            unstable = " · ⚠️ массовое переключение статусов" if self.tracker.is_unstable(ex) else ""
            lines.append(f"{ex}: тикеры {ages[f'{ex} tickers']:.0f} с · кошельки {wallets} · "
                         f"рынков {len(self.state.listings.get(ex, {}))}{unstable}")
        return "\n".join(lines)

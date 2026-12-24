from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog

from arbmon.config import AppConfig
from arbmon.core.clock import Clock
from arbmon.core.models import EdgeStatus, NetworkKey, OrderBook
from arbmon.engine.eta import estimate_eta_s
from arbmon.engine.filters import Gate, GateCounter
from arbmon.engine.margin import required_pct
from arbmon.engine.routes import Route
from arbmon.engine.screener import Candidate
from arbmon.engine.sizing import LegFees, SizePoint, choose_size, walk_cex_cex
from arbmon.engine.state import MarketState
from arbmon.sources.cex.orderbook import fetch_order_book

BookFetcher = Callable[[Any, str, Clock], Awaitable[OrderBook]]

# без своего таймаута медленная биржа держала бы весь цикл до 15 с (таймаут ccxt) на каждом круге
_BOOK_TIMEOUT_S = 5.0
_BREAKER_ERRORS = 3
_BREAKER_OPEN_S = 60.0


@dataclass(frozen=True, slots=True)
class Evaluation:
    points: list[SizePoint]  # возрастающий размер вплоть до оптимума net-USD; пусто = невозможно исполнить
    required: Decimal
    eta_s: float
    fees: LegFees
    fee_known: bool
    withdraw_status: EdgeStatus
    deposit_status: EdgeStatus

    @property
    def best(self) -> SizePoint | None:
        return max(self.points, key=lambda p: p.net_usd) if self.points else None


@dataclass(frozen=True, slots=True)
class Opportunity:
    route: Route
    point: SizePoint
    required_pct: Decimal
    eta_s: float
    confidence: str
    gross_pct: Decimal
    anomaly: bool
    withdraw_status: EdgeStatus
    deposit_status: EdgeStatus
    fees: LegFees
    fee_known: bool
    verified_at: float


class Verifier:
    def __init__(
        self,
        state: MarketState,
        exchanges: Mapping[str, Any],
        config: AppConfig,
        clock: Clock,
        *,
        fetch_book: BookFetcher = fetch_order_book,
    ) -> None:
        self._state = state
        self._exchanges = exchanges
        self._config = config
        self._t = config.thresholds
        self._clock = clock
        self._fetch_book = fetch_book
        self._negative: dict[str, tuple[float, Decimal]] = {}
        self._last_verified: dict[str, float] = {}
        # маршрут -> его сетевые ключи (buy, sell); нужно для invalidate_edges, растёт как остальные кэши
        self._route_keys: dict[str, tuple[NetworkKey, NetworkKey]] = {}
        # circuit breaker по биржам (spec §6.9): лежащая биржа не должна каждый цикл съедать
        # таймауты и бюджет запросов, пока её маршруты всё равно не проверить
        self._book_errors: dict[str, int] = {}
        self._breaker_until: dict[str, float] = {}
        self.counter = GateCounter()
        self._log = structlog.get_logger().bind(component="verifier")

    def should_verify(self, candidate: Candidate) -> bool:
        key = candidate.route.route_key
        now = self._clock.monotonic()
        negative = self._negative.get(key)
        if negative is not None and now < negative[0]:
            if candidate.gross_pct < negative[1] + self._t.negative_cache_rearm_pp:
                return False
        last = self._last_verified.get(key)
        return last is None or now - last >= self._t.active_reverify_s

    def _breaker_open(self, exchange: str) -> bool:
        return self._clock.monotonic() < self._breaker_until.get(exchange, 0.0)

    async def _book(self, exchange: str, symbol: str, route_key: str) -> OrderBook | None:
        try:
            book = await asyncio.wait_for(
                self._fetch_book(self._exchanges[exchange], symbol, self._clock), _BOOK_TIMEOUT_S
            )
        except Exception:
            self._log.exception("orderbook_fetch_failed", route=route_key, exchange=exchange)
            # ошибка засчитывается той бирже, чей стакан не пришёл, а не обеим ногам маршрута
            errors = self._book_errors.get(exchange, 0) + 1
            self._book_errors[exchange] = errors
            if errors >= _BREAKER_ERRORS and not self._breaker_open(exchange):
                self._breaker_until[exchange] = self._clock.monotonic() + _BREAKER_OPEN_S
                self._log.warning("book_breaker_open", exchange=exchange, errors=errors,
                                  open_s=_BREAKER_OPEN_S)
            return None
        self._book_errors[exchange] = 0
        return book

    async def evaluate(self, candidate: Candidate) -> Evaluation | Gate:
        """Обход стакана для одного маршрута; негативный кэш и счётчики гейтов не трогает."""
        route = candidate.route
        buy, sell = route.buy.listing, route.sell.listing
        # свежий статус проверяем до похода за стаканами: недоступный перевод экономит бюджет запросов
        withdraw_status = self._state.edge_status(route.buy.key, "withdraw")
        deposit_status = self._state.edge_status(route.sell.key, "deposit")
        if not withdraw_status.usable or not deposit_status.usable:
            return Gate.TRANSFER
        if (self._state.pending_blocks(route.buy.key, "withdraw")
                or self._state.pending_blocks(route.sell.key, "deposit")):
            return Gate.TRANSFER
        if self._breaker_open(buy.exchange) or self._breaker_open(sell.exchange):
            return Gate.ERROR
        buy_book, sell_book = await asyncio.gather(
            self._book(buy.exchange, buy.symbol, route.route_key),
            self._book(sell.exchange, sell.symbol, route.route_key),
        )
        if buy_book is None or sell_book is None:
            return Gate.ERROR
        if not buy_book.asks or not sell_book.bids:
            # пустая сторона книги — это сбой данных источника, а не "невыгодно": не путать с Gate.NET
            self._log.warning("orderbook_empty", route=route.route_key)
            return Gate.ERROR
        try:
            buy_state = self._state.tracker.state_for(route.buy.key)
            sell_state = self._state.tracker.state_for(route.sell.key)
            if buy_state is None or sell_state is None:
                return Gate.TRANSFER
            fee_known = buy_state.withdraw_fee_fixed is not None
            # кошелёк отдаёт суммы в единицах листинга (лотах), а walk_cex_cex считает в токенах
            fees = LegFees(
                taker_buy=buy.taker_fee,
                taker_sell=sell.taker_fee,
                withdraw_fixed=(buy_state.withdraw_fee_fixed or Decimal(0)) * buy.unit_multiplier,
                withdraw_pct=buy_state.withdraw_fee_pct,
                withdraw_min=(buy_state.withdraw_min * buy.unit_multiplier
                             if buy_state.withdraw_min is not None else None),
                withdraw_max=(buy_state.withdraw_max * buy.unit_multiplier
                             if buy_state.withdraw_max is not None else None),
                deposit_min=(sell_state.deposit_min * sell.unit_multiplier
                            if sell_state.deposit_min is not None else None),
            )
            points = walk_cex_cex(buy_book.asks, sell_book.bids, fees, buy.unit_multiplier,
                                  sell.unit_multiplier, self._t.max_size_usd)
            eta_s = estimate_eta_s(self._config.exchange(buy.exchange).withdraw_processing_min,
                                   sell_state.confirmations, self._config.chain(route.chain))
            default_sigma = float(self._t.vol_default_sigma_1m_pct)
            buy_sigma = self._state.sigma_1m_pct(buy.exchange, buy.symbol)
            sell_sigma = self._state.sigma_1m_pct(sell.exchange, sell.symbol)
            # неизвестная сигма — не повод унаследовать спокойствие другой площадки: подставляем дефолт и берём худшее
            sigma = max(buy_sigma if buy_sigma is not None else default_sigma,
                       sell_sigma if sell_sigma is not None else default_sigma)
            required = required_pct(self._t.min_net_pct, self._t.vol_k, sigma,
                                    self._t.vol_default_sigma_1m_pct, eta_s)
            return Evaluation(points, required, eta_s, fees, fee_known, withdraw_status, deposit_status)
        except Exception:
            # pipeline собирает несколько верификаций через gather: одно "убежавшее" исключение не должно ронять весь цикл
            self._log.exception("evaluate_failed", route=route.route_key)
            return Gate.ERROR

    async def verify(self, candidate: Candidate, now: float) -> Opportunity | Gate:
        route = candidate.route
        key = route.route_key
        self._route_keys[key] = (route.buy.key, route.sell.key)
        self._last_verified[key] = self._clock.monotonic()
        ev = await self.evaluate(candidate)
        if isinstance(ev, Gate):
            self.counter.reject(ev)
            return ev
        best = choose_size(ev.points, ev.required, self._t.min_net_usd)
        if best is None:
            self.counter.reject(Gate.NET)
            self._negative[key] = (self._clock.monotonic() + self._t.negative_cache_s, candidate.gross_pct)
            return Gate.NET
        self._negative.pop(key, None)
        degraded = EdgeStatus.DEGRADED in (ev.withdraw_status, ev.deposit_status)
        confidence = "MEDIUM" if degraded or not ev.fee_known else "HIGH"
        return Opportunity(
            route=route, point=best, required_pct=ev.required, eta_s=ev.eta_s,
            confidence=confidence, gross_pct=candidate.gross_pct,
            anomaly=best.net_pct > self._t.anomaly_net_pct,
            withdraw_status=ev.withdraw_status, deposit_status=ev.deposit_status,
            fees=ev.fees, fee_known=ev.fee_known, verified_at=now,
        )

    def invalidate_edges(self, keys: Iterable[NetworkKey]) -> None:
        # негативный кэш и время верификации переигрываются по событию статуса (spec §3.2)
        changed = set(keys)
        stale = [rk for rk, (bk, sk) in self._route_keys.items() if bk in changed or sk in changed]
        for rk in stale:
            self._negative.pop(rk, None)
            self._last_verified.pop(rk, None)

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from arbmon.config import Thresholds
from arbmon.core.models import EdgeStatus, TopOfBook
from arbmon.engine.filters import Gate, GateCounter
from arbmon.engine.routes import Route, RouteKind, build_routes, classify
from arbmon.engine.state import MarketState
from arbmon.registry.units import power_of_ten_mismatch

_DAY_S = 86_400.0


def per_token_spread(
    ask: Decimal, bid: Decimal, buy_unit: int, sell_unit: int
) -> tuple[Decimal, Decimal, Decimal]:
    """Цена ask и bid за один токен и валовый спред в % без комиссий (spec §9, gate 4)."""
    token_ask = ask / buy_unit
    token_bid = bid / sell_unit
    return token_ask, token_bid, (token_bid - token_ask) / token_ask * 100


def _stale(observed_at: float, now: float, max_age_s: float) -> bool:
    age = now - observed_at
    return age < 0 or age > max_age_s  # откат часов назад не должен делать старые данные свежими


@dataclass(frozen=True, slots=True)
class Candidate:
    route: Route
    kind: RouteKind
    gross_pct: Decimal
    buy_ask: Decimal  # за токен
    sell_bid: Decimal  # за токен
    withdraw_status: EdgeStatus
    deposit_status: EdgeStatus
    observed_at: float


class Screener:
    def __init__(self, state: MarketState, thresholds: Thresholds) -> None:
        self._state = state
        self._t = thresholds
        self.counter = GateCounter()
        # маршруты, о которых этот скан ничего не может сказать (техработы на бирже, устаревшие
        # данные): lifecycle не закрывает их и не переводит в WATCH, иначе после восстановления
        # каждый хронический спред сбросил бы таймер и прислал алерт заново
        self.frozen: set[str] = set()
        self._routes: list[Route] = []
        self._routes_version = -1
        self._notices: list[str] = []
        self._max_sane_ratio = Decimal(10) ** self._t.unit_min_power * (1 - self._t.unit_ratio_tolerance)

    def drain_notices(self) -> list[str]:
        out, self._notices = self._notices, []
        return out

    def _current_routes(self) -> list[Route]:
        if self._routes_version != self._state.version:
            self._routes = build_routes(self._state)
            self._routes_version = self._state.version
        return self._routes

    def _liquid(self, top: TopOfBook, first_seen: float, now: float) -> bool:
        if now - first_seen < _DAY_S:
            return True  # у свежих листингов ещё нет истории за 24 часа
        volume = top.quote_volume_24h
        return volume is not None and volume >= self._t.cex_min_volume_24h_usd

    def _prune_quarantined(self, candidates: list[Candidate]) -> list[Candidate]:
        kept: list[Candidate] = []
        for c in candidates:
            if c.route.asset_key in self._state.quarantine:
                self.counter.reject(Gate.IDENTITY)  # актив ушёл в карантин от более позднего маршрута в этом же скане
            else:
                kept.append(c)
        return kept

    def scan(self, now: float) -> tuple[list[Candidate], list[Candidate]]:
        self.counter = GateCounter()
        self.frozen = set()
        self._state.release_expired_quarantine(now)  # снятый карантин даёт активу шанс вернуться в этом же скане
        live: list[Candidate] = []
        watch: list[Candidate] = []
        tracker = self._state.tracker
        for route in self._current_routes():
            if route.asset_key in self._state.quarantine:
                self.counter.reject(Gate.IDENTITY)
                continue
            buy, sell = route.buy.listing, route.sell.listing
            if tracker.is_unstable(buy.exchange) or tracker.is_unstable(sell.exchange):
                # статусы биржи в массовом флипе ничего не значат (spec §3.3): не LIVE и не WATCH
                self.frozen.add(route.route_key)
                continue
            kind, withdraw, deposit = classify(route, self._state)
            if kind is RouteKind.BLOCKED:
                self.counter.reject(Gate.TRANSFER)
                continue
            buy_top = self._state.tops.get((buy.exchange, buy.symbol))
            sell_top = self._state.tops.get((sell.exchange, sell.symbol))
            if (
                buy_top is None or sell_top is None or buy_top.ask is None or sell_top.bid is None
                or _stale(buy_top.observed_at, now, self._t.max_age_cex_ticker_s)
                or _stale(sell_top.observed_at, now, self._t.max_age_cex_ticker_s)
                or _stale(self._state.wallet_polled_at.get(buy.exchange, 0.0), now, self._t.max_age_wallet_status_s)
                or _stale(self._state.wallet_polled_at.get(sell.exchange, 0.0), now, self._t.max_age_wallet_status_s)
            ):
                self.counter.reject(Gate.FRESHNESS)
                self.frozen.add(route.route_key)  # провал данных — не "спред исчез"
                continue
            ask, bid, gross = per_token_spread(buy_top.ask, sell_top.bid, buy.unit_multiplier,
                                               sell.unit_multiplier)
            passes = (
                gross > self._t.screen_gross_pct if kind is RouteKind.LIVE
                else gross >= self._t.watch_min_gross_pct
            )
            if not passes:
                self.counter.reject(Gate.GROSS)
                continue
            if not (self._liquid(buy_top, buy.first_seen_at, now)
                    and self._liquid(sell_top, sell.first_seen_at, now)):
                self.counter.reject(Gate.LIQUIDITY)
                continue
            ratio = bid / ask
            # gate 8 требует unit sanity для аномалий: разрыв цены за токен ≥85x между биржами на одном контракте
            # почти всегда ошибка юнитов/деноминации, а не спред, а в P1 нет пути LOW
            if ratio >= self._max_sane_ratio:
                k = power_of_ten_mismatch(ratio, tolerance=self._t.unit_ratio_tolerance,
                                          min_power=self._t.unit_min_power)
                reason = f"соотношение цен ~1e{k}" if k is not None else f"соотношение цен {ratio:.0f}x"
                if self._state.quarantine_asset(route.asset_key, reason, now + self._t.unit_quarantine_s):
                    self._notices.append(
                        f"⚠️ карантин {route.asset_key}: {buy.exchange} и {sell.exchange} — "
                        f"{reason} (разные единицы?). Если это листинг вида 1000X, задай unit_overrides."
                    )
                self.counter.reject(Gate.IDENTITY)
                continue
            cand = Candidate(route, kind, gross, ask, bid, withdraw, deposit, now)
            (live if kind is RouteKind.LIVE else watch).append(cand)
        live = self._prune_quarantined(live)
        watch = self._prune_quarantined(watch)
        live.sort(key=lambda c: c.gross_pct, reverse=True)
        return live, watch

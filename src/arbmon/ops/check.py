from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from html import escape, unescape
from typing import Any

from arbmon.alerts.formatter import short_contract
from arbmon.config import AppConfig
from arbmon.core.clock import Clock
from arbmon.engine.filters import Gate
from arbmon.engine.routes import Route, RouteKind, build_routes, classify
from arbmon.engine.screener import Candidate, per_token_spread
from arbmon.engine.state import MarketState
from arbmon.engine.verifier import Verifier
from arbmon.logs import redact_error
from arbmon.registry.addresses import family_of_chain, normalize_contract
from arbmon.registry.chains import CHAINS
from arbmon.sources.cex.client import can_fetch_currencies, fetch_currencies_raw, make_exchange
from arbmon.sources.cex.markets import listings_from_markets
from arbmon.sources.cex.parsers import parse_currencies
from arbmon.sources.cex.wallet_status import WalletStatusTracker

ExchangeFactory = Callable[[str, Mapping[str, str]], Any]
_TAG = re.compile(r"<[^>]+>")
_MAX_NET_ROUTES = 10  # каждый маршрут — это два похода в стакан
_MAX_ROUTES = 40  # длинный список маршрутов не должен разваливать сообщение Telegram


def to_plain(html_text: str) -> str:
    return unescape(_TAG.sub("", html_text))


def _signed_usd(value: Decimal) -> str:
    return f"+${value:,.0f}" if value >= 0 else f"−${-value:,.0f}"


def parse_target(target: str) -> tuple[str | None, str | None]:
    """'ONE' -> ('ONE', None); 'ethereum:0xAbC…' -> (None, 'ethereum:0xabc…')."""
    chain, sep, raw = target.strip().partition(":")
    chain = chain.lower()
    if sep and chain in CHAINS:
        contract = normalize_contract(family_of_chain(chain), raw.strip())
        if contract is not None:
            return None, f"{chain}:{contract}"
    return target.strip(), None


def matching_routes(state: MarketState, target: str) -> list[Route]:
    base, asset_key = parse_target(target)
    routes = build_routes(state)
    if asset_key is not None:
        return [r for r in routes if r.asset_key == asset_key]
    wanted = (base or "").casefold()
    # обе ноги: 1000SATS на одной бирже и SATS на другой — один и тот же токен
    return [r for r in routes
            if wanted in (r.buy.listing.base_id.casefold(), r.sell.listing.base_id.casefold())]


def _candidate(state: MarketState, route: Route, now: float) -> Candidate | None:
    kind, withdraw, deposit = classify(route, state)
    buy, sell = route.buy.listing, route.sell.listing
    buy_top = state.tops.get((buy.exchange, buy.symbol))
    sell_top = state.tops.get((sell.exchange, sell.symbol))
    if buy_top is None or sell_top is None or buy_top.ask is None or sell_top.bid is None:
        return None
    ask, bid, gross = per_token_spread(buy_top.ask, sell_top.bid, buy.unit_multiplier,
                                       sell.unit_multiplier)
    return Candidate(route, kind, gross, ask, bid, withdraw, deposit, now)


def _gross(state: MarketState, route: Route, now: float) -> str:
    cand = _candidate(state, route, now)
    return "нет цен" if cand is None else f"{cand.gross_pct:+.1f}%"


async def net_lines(
    state: MarketState, verifier: Verifier, routes: Sequence[Route], now: float,
    min_net_usd: Decimal,
) -> dict[str, str]:
    """Обход стакана для лучших LIVE-маршрутов (spec §13.1: net по размеру)."""
    cands = sorted(
        (c for c in (_candidate(state, r, now) for r in routes)
         if c is not None and c.kind is RouteKind.LIVE and c.gross_pct > 0),
        key=lambda c: c.gross_pct, reverse=True,
    )[:_MAX_NET_ROUTES]
    evaluations = await asyncio.gather(*(verifier.evaluate(c) for c in cands))
    out: dict[str, str] = {}
    for cand, ev in zip(cands, evaluations, strict=True):
        key = cand.route.route_key
        if isinstance(ev, Gate):
            out[key] = f"стаканы: не получилось ({ev.value})"
            continue
        best = ev.best
        if best is None:
            out[key] = "по стаканам сделка невозможна (глубина или лимиты вывода/депозита)"
            continue
        ok = best.net_pct >= ev.required and best.net_usd >= min_net_usd
        out[key] = (f"{'✅' if ok else '❌'} net {best.net_pct:+.1f}% на ${best.cost_usd:,.0f} "
                    f"({_signed_usd(best.net_usd)}), нужно ≥ {ev.required:.1f}% · "
                    f"ETA ~{ev.eta_s / 60:.0f} мин")
    return out


def _network_lines(state: MarketState, base: str | None, asset_key: str | None) -> list[str]:
    nets: dict[str, list[str]] = defaultdict(list)
    ids: dict[str, set[str]] = defaultdict(set)
    states = sorted(state.tracker.states().items(), key=lambda kv: (kv[0].exchange, kv[0].network_code))
    for key, net in states:
        chain = state.alias_map.chain_for(key.exchange, key.network_code)
        contract = normalize_contract(family_of_chain(chain), net.contract) if chain else None
        if base is not None:
            if key.currency_id.casefold() != base.casefold():
                continue
        elif contract is None or f"{chain}:{contract}" != asset_key:
            continue
        ids[key.exchange].add(key.currency_id.casefold())
        if chain is None:
            where = "сеть не сопоставлена"
        else:
            where = f"{chain} {short_contract(contract)}" if contract else f"{chain}, нет контракта"
        nets[key.exchange].append(f"{escape(key.network_code)}→{escape(where)} "
                                  f"(деп {net.deposit.value}, выв {net.withdraw.value})")
    if base is not None:
        for exchange, listings in state.listings.items():
            if any(lst.base_id.casefold() == base.casefold() for lst in listings.values()):
                ids[exchange].add(base.casefold())
    lines = []
    for exchange in sorted(ids):
        symbols = sorted(lst.symbol for lst in state.listings.get(exchange, {}).values()
                         if lst.base_id.casefold() in ids[exchange])
        lines.append(f"{escape(exchange)}: {escape(', '.join(symbols)) or 'нет спота USDT/USDC'}"
                     f" · сети: {', '.join(nets[exchange]) or 'нет статусов (ключи?)'}")
    return lines


def check_report(
    state: MarketState, target: str, now: float, nets: Mapping[str, str] | None = None
) -> str:
    """Почему алерта (не) будет: листинги, сети с контрактами, статусы, каждый маршрут."""
    base, asset_key = parse_target(target)
    lines = [f"🔎 <b>{escape(base.upper() if base is not None else str(asset_key))}</b>"]
    lines += _network_lines(state, base, asset_key)
    routes = matching_routes(state, target)
    if not routes:
        lines.append("маршрутов нет: у бирж не совпал контракт, сеть не сопоставлена "
                     "(arbmon network-codes) или нет статусов кошельков")
        return "\n".join(lines)
    lines.append(f"маршрутов {len(routes)}:")
    sorted_routes = sorted(routes, key=lambda r: r.route_key)
    for r in sorted_routes[:_MAX_ROUTES]:
        kind, withdraw, deposit = classify(r, state)
        quarantine = " · 🚫 карантин" if r.asset_key in state.quarantine else ""
        # рынок и код сети на каждой ноге — иначе разные рынки/сети одной и той же
        # пары бирж (напр. ONE/USDT@ERC20 и ONE/USDC@BSC) неразличимы в списке маршрутов
        lines.append(
            f"{escape(r.buy.listing.exchange)} {escape(r.buy.listing.symbol)}@{escape(r.buy.key.network_code)} → "
            f"{escape(r.sell.listing.exchange)} {escape(r.sell.listing.symbol)}@{escape(r.sell.key.network_code)} "
            f"({escape(r.chain)}): вывод {withdraw.value} · депозит {deposit.value} · "
            f"gross {_gross(state, r, now)} · {kind.value}{quarantine}"
        )
        if nets and r.route_key in nets:
            lines.append(f"   {escape(nets[r.route_key])}")
    if len(sorted_routes) > _MAX_ROUTES:
        lines.append(f"… и ещё {len(sorted_routes) - _MAX_ROUTES} маршрутов")
    return "\n".join(lines)


async def load_snapshot(
    config: AppConfig,
    exchanges: Mapping[str, Any],
    credentials_for: Callable[[str], Mapping[str, str]],
    clock: Clock,
) -> tuple[MarketState, dict[str, str]]:
    """Разовое состояние для `arbmon check` вне работающего сервиса."""
    t = config.thresholds
    tracker = WalletStatusTracker(
        clock, confirm_polls=t.flap_confirm_polls, mass_flip_pct=t.mass_flip_pct,
        mass_flip_min_keys=t.mass_flip_min_keys, unreliable_pct=t.unreliable_flag_pct,
    )
    state = MarketState(config, tracker)

    async def load(exchange_id: str, ex: Any) -> None:
        markets = await ex.load_markets()
        state.update_listings(exchange_id, listings_from_markets(
            exchange_id, markets, unit_overrides=config.unit_overrides.get(exchange_id, {}),
            first_seen={}, now=clock.now()))
        if can_fetch_currencies(exchange_id, credentials_for(exchange_id)):
            rows = parse_currencies(exchange_id, await fetch_currencies_raw(ex))
            state.update_rows(exchange_id, rows)  # тот же порядок, что у WalletPoller: сначала alias map
            tracker.apply(exchange_id, rows)
            state.mark_wallet_polled(exchange_id, clock.now())
        state.update_tickers(exchange_id, await ex.fetch_tickers(), clock.now())

    results = await asyncio.gather(*(load(i, ex) for i, ex in exchanges.items()),
                                   return_exceptions=True)
    # та же редакция query string, что и smoke-regions — иначе подписанный запрос
    # (с сигнатурой в URL) утёк бы в текст, который печатается/копируется в чаты
    failures = {i: redact_error(r)
                for i, r in zip(exchanges, results, strict=True) if isinstance(r, BaseException)}
    return state, failures


async def run_check(
    config: AppConfig,
    credentials_for: Callable[[str], Mapping[str, str]],
    clock: Clock,
    target: str,
    *,
    exchange_ids: Sequence[str] | None = None,
    exchange_factory: ExchangeFactory = make_exchange,
) -> tuple[str, dict[str, str]]:
    ids = list(exchange_ids) if exchange_ids is not None else [e.id for e in config.exchanges]
    exchanges = {i: exchange_factory(i, credentials_for(i)) for i in ids}
    try:
        state, failures = await load_snapshot(config, exchanges, credentials_for, clock)
        verifier = Verifier(state, exchanges, config, clock)
        now = clock.now()
        nets = await net_lines(state, verifier, matching_routes(state, target), now,
                               config.thresholds.min_net_usd)
        return check_report(state, target, now, nets), failures
    finally:
        await asyncio.gather(*(ex.close() for ex in exchanges.values()), return_exceptions=True)

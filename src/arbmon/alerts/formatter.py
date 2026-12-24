from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from typing import Protocol

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from arbmon.alerts.queue import ChatKind
from arbmon.core.models import EventKind, NetworkKey, StatusEvent
from arbmon.engine.eta import eta_bucket
from arbmon.engine.lifecycle import AlertGroup
from arbmon.engine.screener import Candidate
from arbmon.engine.verifier import Opportunity
from arbmon.registry.chains import CHAINS

# Шаблоны страниц бирж: {B}/{Q} — в верхнем регистре, {b}/{q} — в нижнем. Не из API, поэтому
# могут устареть: во время shadow run (deploy/SHADOW_RUN.md) кликнуть каждую и поправить здесь.
_TRADE_URLS = {
    "binance": "https://www.binance.com/en/trade/{B}_{Q}?type=spot",
    "mexc": "https://www.mexc.com/exchange/{B}_{Q}",
    "gate": "https://www.gate.com/trade/{B}_{Q}",
    "bybit": "https://www.bybit.com/en/trade/spot/{B}/{Q}",
    "okx": "https://www.okx.com/trade-spot/{b}-{q}",
    "bitget": "https://www.bitget.com/spot/{B}{Q}",
    "kucoin": "https://www.kucoin.com/trade/{B}-{Q}",
    "htx": "https://www.htx.com/trade/{b}_{q}",
}
_DEPOSIT_URLS = {
    "binance": "https://www.binance.com/en/my/wallet/account/main/deposit/crypto/{B}",
    "mexc": "https://www.mexc.com/assets/deposit/{B}",
    "gate": "https://www.gate.com/myaccount/deposit/{B}",
    "bybit": "https://www.bybit.com/user/assets/deposit",
    "okx": "https://www.okx.com/balance/recharge/{b}",
    "bitget": "https://www.bitget.com/asset/recharge",
    "kucoin": "https://www.kucoin.com/assets/coin/{B}",
    "htx": "https://www.htx.com/en-us/finance/deposit/{b}",
}
_WITHDRAW_URLS = {
    "binance": "https://www.binance.com/en/my/wallet/account/main/withdrawal/crypto/{B}",
    "mexc": "https://www.mexc.com/assets/withdraw/{B}",
    "gate": "https://www.gate.com/myaccount/withdraw/{B}",
    "bybit": "https://www.bybit.com/user/assets/withdraw",
    "okx": "https://www.okx.com/balance/withdrawal/{b}",
    "bitget": "https://www.bitget.com/asset/withdraw",
    "kucoin": "https://www.kucoin.com/assets/withdraw/{B}",
    "htx": "https://www.htx.com/en-us/finance/withdraw/{b}",
}
_CALLBACKS = {"rc", "mu", "fb"}


class EdgeHistory(Protocol):
    def flaps_24h(self, key: NetworkKey, now: float) -> int: ...
    def last_change_at(self, key: NetworkKey) -> float | None: ...


def _fill(pattern: str | None, base: str, quote: str = "") -> str | None:
    if pattern is None:
        return None
    return pattern.format(B=base.upper(), Q=quote.upper(), b=base.lower(), q=quote.lower())


def trade_url(exchange: str, base: str, quote: str) -> str | None:
    return _fill(_TRADE_URLS.get(exchange), base, quote)


def deposit_url(exchange: str, base: str) -> str | None:
    return _fill(_DEPOSIT_URLS.get(exchange), base)


def withdraw_url(exchange: str, base: str) -> str | None:
    return _fill(_WITHDRAW_URLS.get(exchange), base)


def _pct(value: Decimal) -> str:
    return f"{value:+.1f}%"


def _usd(value: Decimal) -> str:
    return f"${value:,.0f}"


def _num(value: Decimal) -> str:
    if value == 0:
        return "0"
    # ".6g" уходит в экспоненциальную запись за пределами ~1e-6..1e6 — а это ровно диапазон
    # количеств токенов и цен мемкоинов, которые показывает бот; печатаем всегда позиционно,
    # округлив до 6 значащих цифр (normalize() голого целого даёт вид "2E+4" — ",f" всё равно
    # печатает его позиционно, "20,000")
    q = value.quantize(Decimal(1).scaleb(value.adjusted() - 5))
    return format(q.normalize(), ",f")


def _hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%d.%m %H:%M UTC")


def short_contract(contract: str) -> str:
    return f"{contract[:6]}…{contract[-4:]}"


def _ago(now: float, ts: float | None) -> str:
    if ts is None:
        # None — это ещё и "истории пока нет" (свежий деплой, только что увиденная сеть),
        # а не только "без изменений": формулировка не должна вводить в заблуждение
        return "без изменений за 24 ч или с запуска бота"
    minutes = int(max(0.0, now - ts) // 60)
    return f"изменён {minutes} мин назад" if minutes < 60 else f"изменён {minutes // 60} ч назад"


def _route_line(
    i: int, o: Opportunity, watch_since: float | None, history: EdgeHistory, now: float
) -> str:
    buy, sell = o.route.buy, o.route.sell
    p = o.point
    base = escape(buy.listing.base_id)
    avg_buy = p.cost_usd / p.tokens_gross
    avg_sell = p.usd_out / (1 - o.fees.taker_sell) / p.tokens_received
    # комиссия вывода в токенах; печатаем в единице листинга биржи (лоте), а ≈ $ считаем
    # как и раньше — по токенам и цене покупки за токен (20000 токенов при unit_multiplier
    # 1000 — это "20", а не "20000")
    fee_amount = o.fees.withdraw_fixed / buy.listing.unit_multiplier
    fee = (f"{_num(fee_amount)} {base} ≈ ${o.fees.withdraw_fixed * avg_buy:,.2f}"
           if o.fee_known else "неизвестна")
    if o.fees.withdraw_pct:
        fee += f" + {o.fees.withdraw_pct * 100:.2f}%"
    if o.fees.withdraw_max is not None:
        fee += f" · max {_num(o.fees.withdraw_max / buy.listing.unit_multiplier)}"
    lines = [
        f"{i}) <b>{escape(buy.listing.exchange)}</b> → {escape(o.route.chain)} "
        f"({escape(buy.key.network_code)}→{escape(sell.key.network_code)}) → "
        f"<b>{escape(sell.listing.exchange)}</b>   <b>{_pct(p.net_pct)}</b> на {_usd(p.cost_usd)} "
        # уверенность у каждой строки: группа HIGH может содержать MEDIUM-маршрут с большим net
        f"(+{_usd(p.net_usd)})   ETA ~{o.eta_s / 60:.0f} мин ({eta_bucket(o.eta_s)}) · "
        f"{escape(o.confidence)}",
        # avg — за единицу листинга (лот 1000X), как цену показывает сама биржа: иначе её не сверить
        # со стаканом; ≈ $ у комиссии по-прежнему считается за токен
        f"   BUY {escape(buy.listing.symbol)} avg {_num(avg_buy * buy.listing.unit_multiplier)} · "
        f"вывод {o.withdraw_status.value} ({_ago(now, history.last_change_at(buy.key))}) · "
        f"комиссия {fee}",
        f"   SELL {escape(sell.listing.symbol)} avg {_num(avg_sell * sell.listing.unit_multiplier)} · "
        f"депозит {o.deposit_status.value} "
        f"({_ago(now, history.last_change_at(sell.key))}) · "
        f"миганий за 24ч: {history.flaps_24h(sell.key, now)}",
    ]
    if watch_since is not None:
        lines.append(f"   👀 был в WATCH с {_hhmm(watch_since)}")
    return "\n".join(lines)


def _links(group: AlertGroup) -> list[str]:
    sell = group.opportunities[0].route.sell.listing
    pages: list[tuple[str, str | None]] = []
    for o in group.opportunities:
        lst = o.route.buy.listing
        pages.append((f"{lst.exchange} купить", trade_url(lst.exchange, lst.base_id, lst.quote)))
        pages.append((f"{lst.exchange} вывод", withdraw_url(lst.exchange, lst.base_id)))
    pages.append((f"{sell.exchange} депозит", deposit_url(sell.exchange, sell.base_id)))
    pages.append((f"{sell.exchange} продать", trade_url(sell.exchange, sell.base_id, sell.quote)))
    seen: set[str] = set()
    out: list[str] = []
    for label, url in pages:
        if url is not None and url not in seen:
            seen.add(url)
            out.append(f'<a href="{escape(url)}">{escape(label)}</a>')
    return out


def _contracts(group: AlertGroup) -> str:
    # маршруты одной группы могут идти разными сетями (токен на ETH и на BSC): проверять
    # перед переводом нужно контракт именно своей сети, поэтому показываем все, а не только лучший
    pairs = dict.fromkeys((o.route.chain, o.route.contract) for o in group.opportunities)
    links = []
    for chain_id, contract in pairs:
        chain = CHAINS.get(chain_id)
        explorer = chain.explorer_token_url.format(address=contract) if chain else ""
        links.append(f'<a href="{escape(explorer)}">{escape(short_contract(contract))}</a> '
                     f"({escape(chain_id)})")
    label = "Контракт" if len(links) == 1 else "Контракты"
    return f"{label} ✅ " + " · ".join(links)


def format_alert(group: AlertGroup, now: float, history: EdgeHistory) -> str:
    best = group.opportunities[0]
    sell = best.route.sell.listing
    base = escape(sell.base_id.upper())
    icon = "🟢" if group.confidence == "HIGH" else "🟡"
    head = (
        f"{icon} <b>{base}</b> → SELL <b>{escape(sell.exchange)}</b> {escape(sell.symbol)} · "
        f"{group.confidence} · лучший {_pct(best.point.net_pct)} net на {_usd(best.point.cost_usd)} "
        f"(+{_usd(best.point.net_usd)}) · нужно ≥ {best.required_pct:.1f}%"
    )
    body = [
        _route_line(i, o, group.watch_since.get(o.route.route_key), history, now)
        for i, o in enumerate(group.opportunities, start=1)
    ]
    units = {o.route.buy.listing.unit_multiplier for o in group.opportunities} | {sell.unit_multiplier}
    footer = [
        f"{_contracts(group)} · единицы {'1:1' if units == {1} else 'с пересчётом ✅'}",
    ]
    if any(o.anomaly for o in group.opportunities):
        footer.append("⚠️ аномально высокий спред: проверь анонсы (делистинг, миграция, свап токена)")
    if not all(o.fee_known for o in group.opportunities):
        footer.append("⚠️ комиссия вывода у части бирж неизвестна: профит может быть завышен")
    footer.append("Ссылки: " + " · ".join(_links(group)))
    return "\n".join([head, *body, *footer])


def format_watch(c: Candidate) -> str:
    r = c.route
    if not c.deposit_status.usable:
        block = f"депозит {r.sell.listing.exchange} ({c.deposit_status.value})"
    else:
        block = f"вывод {r.buy.listing.exchange} ({c.withdraw_status.value})"
    return (
        f"👀 <b>{escape(r.sell.listing.base_id.upper())}</b> · {escape(r.buy.listing.exchange)}→"
        f"{escape(r.sell.listing.exchange)} ({escape(r.chain)}) {_pct(c.gross_pct)} gross · "
        f"блокирует только {escape(block)} · контракт совпадает · алерт придёт в момент открытия"
    )


_EVENT_TEXT = {
    EventKind.DEPOSIT_OPENED: "🔓 {ex} открыл ДЕПОЗИТ {cur} ({net})",
    EventKind.WITHDRAW_OPENED: "🔓 {ex} открыл ВЫВОД {cur} ({net})",
    EventKind.DEPOSIT_CLOSED: "🔒 {ex} закрыл депозит {cur} ({net})",
    EventKind.WITHDRAW_CLOSED: "🔒 {ex} закрыл вывод {cur} ({net})",
    EventKind.DEPOSIT_DEGRADED: "🐢 {ex}: депозит {cur} ({net}) с задержками",
    EventKind.WITHDRAW_DEGRADED: "🐢 {ex}: вывод {cur} ({net}) с задержками",
    EventKind.CONTRACT_CHANGED: "⚠️ {ex} сменил контракт {cur} ({net}): {old} → {new}",
    EventKind.NEW_NETWORK: "🆕 {ex}: новая сеть {net} для {cur}",
    EventKind.NEW_LISTING: "🆕 листинг {ex} {detail}",
    EventKind.MASS_FLIP: "🛠 {ex}: {detail}",
    EventKind.FLAG_UNRELIABLE: "⚠️ {ex}: {detail}",
}


def format_event(ev: StatusEvent) -> str:
    text = _EVENT_TEXT[ev.kind].format(
        ex=escape(ev.exchange), cur=escape(ev.currency_id or ""), net=escape(ev.network_code or ""),
        old=escape(ev.old or ""), new=escape(ev.new or ""), detail=escape(ev.detail),
    )
    if ev.kind in (EventKind.DEPOSIT_OPENED, EventKind.WITHDRAW_OPENED) and ev.flaps_24h > 1:
        text += f" · миганий за 24ч: {ev.flaps_24h}"
    if ev.during_downtime:
        text += " · изменилось, пока бот лежал"
    return text


def event_target(ev: StatusEvent, relevant_keys: set[NetworkKey]) -> ChatKind | None:
    # новый листинг — служебное: в events идут только активы с маршрутом или WATCH (spec §3.3),
    # а у только что появившегося рынка их ещё нет
    if ev.kind in (EventKind.MASS_FLIP, EventKind.FLAG_UNRELIABLE, EventKind.CONTRACT_CHANGED,
                   EventKind.NEW_LISTING):
        return ChatKind.ADMIN
    return ChatKind.EVENTS if ev.key in relevant_keys else None


def alert_keyboard(alert_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 Пересчитать", callback_data=f"rc:{alert_id}"),
        InlineKeyboardButton(text="🔇 1ч", callback_data=f"mu:{alert_id}:1"),
        InlineKeyboardButton(text="🔇 24ч", callback_data=f"mu:{alert_id}:24"),
        InlineKeyboardButton(text="✅", callback_data=f"fb:{alert_id}:1"),
        InlineKeyboardButton(text="❌", callback_data=f"fb:{alert_id}:0"),
    ]])


_UINT_RE = re.compile(r"[0-9]{1,18}")


def _parse_uint(raw: str) -> int | None:
    # int()/str.isdigit() тоже принимают знак и юникодные цифры (напр. полноширинные) —
    # берём только ASCII 0-9 и ограничиваем длину, чтобы int() не звал на произвольный ввод
    return int(raw) if _UINT_RE.fullmatch(raw) else None


def parse_callback(data: str) -> tuple[str, int, int | None] | None:
    parts = data.split(":")
    if len(parts) not in (2, 3) or parts[0] not in _CALLBACKS:
        return None
    alert_id = _parse_uint(parts[1])
    if alert_id is None:
        return None
    arg: int | None = None
    if len(parts) == 3:
        arg = _parse_uint(parts[2])
        if arg is None:
            return None
    return parts[0], alert_id, arg

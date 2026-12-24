from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import aiosqlite

from arbmon.core.models import EventKind, NetworkKey, NetworkState, StatusEvent
from arbmon.storage.db import write_tx

if TYPE_CHECKING:
    from arbmon.engine.verifier import Opportunity

_FLAP_KINDS = (
    EventKind.DEPOSIT_OPENED, EventKind.WITHDRAW_OPENED,
    EventKind.DEPOSIT_CLOSED, EventKind.WITHDRAW_CLOSED,
)
_Row = tuple[str, str | None, int]


class NetworkStateRepo:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._saved: dict[NetworkKey, _Row] = {}

    async def load(
        self,
    ) -> tuple[dict[NetworkKey, NetworkState], dict[NetworkKey, tuple[NetworkState, int]]]:
        rows = await self._db.execute_fetchall(
            "SELECT exchange, currency_id, network_code, state_json, pending_json, pending_polls "
            "FROM network_states"
        )
        confirmed: dict[NetworkKey, NetworkState] = {}
        pending: dict[NetworkKey, tuple[NetworkState, int]] = {}
        for r in rows:
            key = NetworkKey(r["exchange"], r["currency_id"], r["network_code"])
            confirmed[key] = NetworkState.from_json(r["state_json"])
            if r["pending_json"] is not None:
                pending[key] = (NetworkState.from_json(r["pending_json"]), int(r["pending_polls"]))
            self._saved[key] = (r["state_json"], r["pending_json"], int(r["pending_polls"]))
        return confirmed, pending

    async def save_exchange(
        self,
        exchange: str,
        confirmed: Mapping[NetworkKey, NetworkState],
        pending: Mapping[NetworkKey, tuple[NetworkState, int]],
        now: float,
    ) -> None:
        async with write_tx(self._db):
            current: dict[NetworkKey, _Row] = {}
            for key, state in confirmed.items():
                p = pending.get(key)
                current[key] = (state.to_json(), p[0].to_json() if p else None, p[1] if p else 0)
            previous = {k: v for k, v in self._saved.items() if k.exchange == exchange}
            upserts = [(k, v) for k, v in current.items() if previous.get(k) != v]
            deletes = [k for k in previous if k not in current]
            if not upserts and not deletes:
                return
            await self._db.executemany(
                "INSERT INTO network_states (exchange, currency_id, network_code, state_json, "
                "pending_json, pending_polls, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (exchange, currency_id, network_code) DO UPDATE SET "
                "state_json = excluded.state_json, pending_json = excluded.pending_json, "
                "pending_polls = excluded.pending_polls, updated_at = excluded.updated_at",
                [(k.exchange, k.currency_id, k.network_code, v[0], v[1], v[2], now) for k, v in upserts],
            )
            await self._db.executemany(
                "DELETE FROM network_states WHERE exchange = ? AND currency_id = ? AND network_code = ?",
                [(k.exchange, k.currency_id, k.network_code) for k in deletes],
            )
        # кэш сохранённого — только после commit: после отката следующий опрос повторит эти записи
        for k, v in upserts:
            self._saved[k] = v
        for k in deletes:
            self._saved.pop(k, None)

    async def insert_events(self, events: Iterable[StatusEvent]) -> None:
        async with write_tx(self._db):
            await self._db.executemany(
                "INSERT INTO status_events (kind, exchange, currency_id, network_code, old, new, at, "
                "flaps_24h, during_downtime, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(e.kind.value, e.exchange, e.currency_id, e.network_code, e.old, e.new, e.at,
                  e.flaps_24h, int(e.during_downtime), e.detail) for e in events],
            )

    async def load_flap_times(self, since: float) -> dict[NetworkKey, list[float]]:
        placeholders = ",".join("?" for _ in _FLAP_KINDS)
        rows = await self._db.execute_fetchall(
            "SELECT exchange, currency_id, network_code, at FROM status_events "
            f"WHERE at >= ? AND kind IN ({placeholders}) ORDER BY at",
            (since, *(k.value for k in _FLAP_KINDS)),
        )
        out: dict[NetworkKey, list[float]] = defaultdict(list)
        for r in rows:
            out[NetworkKey(r["exchange"], r["currency_id"], r["network_code"])].append(r["at"])
        return dict(out)

    async def load_unstable(self) -> dict[str, int]:
        rows = await self._db.execute_fetchall(
            "SELECT exchange, stable_polls FROM exchange_flags WHERE unstable = 1"
        )
        return {r["exchange"]: int(r["stable_polls"]) for r in rows}

    async def save_unstable(self, unstable: Mapping[str, int], now: float) -> None:
        async with write_tx(self._db):
            await self._db.execute("DELETE FROM exchange_flags")
            await self._db.executemany(
                "INSERT INTO exchange_flags (exchange, unstable, stable_polls, updated_at) "
                "VALUES (?, 1, ?, ?)",
                [(ex, polls, now) for ex, polls in unstable.items()],
            )


class ListingRepo:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def load_first_seen(self, exchange: str) -> dict[str, float]:
        rows = await self._db.execute_fetchall(
            "SELECT symbol, first_seen_at FROM listings_seen WHERE exchange = ?", (exchange,)
        )
        return {r["symbol"]: r["first_seen_at"] for r in rows}

    async def save_first_seen(self, exchange: str, mapping: Mapping[str, float]) -> None:
        async with write_tx(self._db):
            await self._db.executemany(
                "INSERT OR IGNORE INTO listings_seen (exchange, symbol, first_seen_at) VALUES (?, ?, ?)",
                [(exchange, s, t) for s, t in mapping.items()],
            )


@dataclass
class RouteState:
    route_key: str
    group_key: str
    state: str  # значения: ACTIVE | CLOSED | WATCH
    first_seen_at: float
    last_seen_at: float
    chronic_since: float
    cooldown_until: float = 0.0
    last_alert_net_pct: Decimal | None = None
    last_alert_confidence: str | None = None
    watch_since: float | None = None
    watch_notified_at: float | None = None


class RouteStateRepo:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def load_all(self) -> dict[str, RouteState]:
        rows = await self._db.execute_fetchall("SELECT * FROM route_states")
        out: dict[str, RouteState] = {}
        for r in rows:
            out[r["route_key"]] = RouteState(
                route_key=r["route_key"], group_key=r["group_key"], state=r["state"],
                first_seen_at=r["first_seen_at"], last_seen_at=r["last_seen_at"],
                chronic_since=r["chronic_since"], cooldown_until=r["cooldown_until"],
                last_alert_net_pct=Decimal(r["last_alert_net_pct"])
                if r["last_alert_net_pct"] is not None else None,
                last_alert_confidence=r["last_alert_confidence"],
                watch_since=r["watch_since"], watch_notified_at=r["watch_notified_at"],
            )
        return out

    async def upsert(self, states: Iterable[RouteState]) -> None:
        # общее соединение и его write_tx — как у остальных репозиториев
        async with write_tx(self._db):
            await self._db.executemany(
                "INSERT INTO route_states (route_key, group_key, state, first_seen_at, last_seen_at, "
                "chronic_since, cooldown_until, last_alert_net_pct, last_alert_confidence, watch_since, "
                "watch_notified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (route_key) DO UPDATE SET group_key = excluded.group_key, "
                "state = excluded.state, first_seen_at = excluded.first_seen_at, "
                "last_seen_at = excluded.last_seen_at, chronic_since = excluded.chronic_since, "
                "cooldown_until = excluded.cooldown_until, "
                "last_alert_net_pct = excluded.last_alert_net_pct, "
                "last_alert_confidence = excluded.last_alert_confidence, "
                "watch_since = excluded.watch_since, watch_notified_at = excluded.watch_notified_at",
                [(s.route_key, s.group_key, s.state, s.first_seen_at, s.last_seen_at, s.chronic_since,
                  s.cooldown_until,
                  str(s.last_alert_net_pct) if s.last_alert_net_pct is not None else None,
                  s.last_alert_confidence, s.watch_since, s.watch_notified_at) for s in states],
            )


class MuteRepo:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._mutes: dict[str, float] = {}

    async def load(self) -> None:
        rows = await self._db.execute_fetchall("SELECT key, until FROM mutes")
        self._mutes = {r["key"]: r["until"] for r in rows}

    async def mute(self, key: str, until: float) -> None:
        async with write_tx(self._db):
            await self._db.execute(
                "INSERT INTO mutes (key, until) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET until = excluded.until", (key, until)
            )
        self._mutes[key] = until  # обновляем in-memory копию только после успешного commit

    def is_muted(self, keys: Iterable[str], now: float) -> bool:
        return any(self._mutes.get(k, 0.0) > now for k in keys)


@dataclass
class AlertRouteRow:
    alert_id: int
    route_key: str
    rank: int
    buy_key: str
    sell_key: str
    sell_exchange: str
    sell_symbol: str
    cost_usd: Decimal
    tokens_received: Decimal
    sell_unit: int
    sell_taker: Decimal
    net_pct: Decimal
    eta_s: float
    confidence: str
    sent_at: float
    outcome_eta_net_pct: Decimal | None
    outcome_2eta_net_pct: Decimal | None
    outcome_label: str | None


def _dec_or_none(value: str | None) -> Decimal | None:
    return Decimal(value) if value is not None else None


class AlertRepo:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def insert_alert(self, group_key: str, chat: str, sent_at: float, confidence: str) -> int:
        async with write_tx(self._db):
            cur = await self._db.execute(
                "INSERT INTO alerts (group_key, chat, sent_at, confidence) VALUES (?, ?, ?, ?)",
                (group_key, chat, sent_at, confidence),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    async def delete_alert(self, alert_id: int) -> None:
        # недоставленный алерт пользователь не видел: его строки не должны попасть ни в разметку,
        # ни в precision; повторный алерт запишет свои (alert_routes — первыми, из-за внешнего ключа)
        async with write_tx(self._db):
            await self._db.execute("DELETE FROM alert_routes WHERE alert_id = ?", (alert_id,))
            await self._db.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))

    async def set_message_id(self, alert_id: int, message_id: int) -> None:
        async with write_tx(self._db):
            await self._db.execute("UPDATE alerts SET message_id = ? WHERE id = ?", (message_id, alert_id))

    async def insert_routes(self, alert_id: int, opps: Sequence[Opportunity]) -> None:
        async with write_tx(self._db):
            await self._db.executemany(
                "INSERT INTO alert_routes (alert_id, route_key, rank, buy_key, sell_key, sell_exchange, "
                "sell_symbol, cost_usd, tokens_received, sell_unit, sell_taker, net_pct, eta_s, "
                "confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(alert_id, o.route.route_key, rank, o.route.buy.key.serialize(),
                  o.route.sell.key.serialize(), o.route.sell.listing.exchange,
                  o.route.sell.listing.symbol, str(o.point.cost_usd), str(o.point.tokens_received),
                  o.route.sell.listing.unit_multiplier, str(o.fees.taker_sell), str(o.point.net_pct),
                  o.eta_s, o.confidence) for rank, o in enumerate(opps)],
            )

    async def _select(self, where: str, params: tuple[object, ...]) -> list[AlertRouteRow]:
        rows = await self._db.execute_fetchall(
            "SELECT r.*, a.sent_at AS sent_at FROM alert_routes r JOIN alerts a ON a.id = r.alert_id "
            f"WHERE {where} ORDER BY r.alert_id, r.rank", params,
        )
        return [
            AlertRouteRow(
                alert_id=r["alert_id"], route_key=r["route_key"], rank=r["rank"],
                buy_key=r["buy_key"], sell_key=r["sell_key"], sell_exchange=r["sell_exchange"],
                sell_symbol=r["sell_symbol"], cost_usd=Decimal(r["cost_usd"]),
                tokens_received=Decimal(r["tokens_received"]), sell_unit=r["sell_unit"],
                sell_taker=Decimal(r["sell_taker"]), net_pct=Decimal(r["net_pct"]),
                eta_s=r["eta_s"], confidence=r["confidence"], sent_at=r["sent_at"],
                outcome_eta_net_pct=_dec_or_none(r["outcome_eta_net_pct"]),
                outcome_2eta_net_pct=_dec_or_none(r["outcome_2eta_net_pct"]),
                outcome_label=r["outcome_label"],
            )
            for r in rows
        ]

    async def routes_for(self, alert_id: int) -> list[AlertRouteRow]:
        return await self._select("r.alert_id = ?", (alert_id,))

    async def group_key_for(self, alert_id: int) -> str | None:
        rows = await self._db.execute_fetchall("SELECT group_key FROM alerts WHERE id = ?", (alert_id,))
        return next((r["group_key"] for r in rows), None)

    async def due_outcomes(self, now: float) -> list[AlertRouteRow]:
        return await self._select(
            "(r.outcome_label IS NULL AND a.sent_at + r.eta_s <= ?) OR "
            "(r.outcome_label IS NOT NULL AND r.outcome_2eta_net_pct IS NULL "
            "AND a.sent_at + 2 * r.eta_s <= ?)",
            (now, now),
        )

    async def set_outcome(
        self, alert_id: int, route_key: str, which: str, net_pct: Decimal | None, label: str | None
    ) -> None:
        value = str(net_pct) if net_pct is not None else None
        async with write_tx(self._db):
            if which == "eta":
                await self._db.execute(
                    "UPDATE alert_routes SET outcome_eta_net_pct = ?, outcome_label = ? "
                    "WHERE alert_id = ? AND route_key = ?", (value, label, alert_id, route_key))
            else:
                # тонкий стакан на 2*ETA не даёт net: сохраняем "NaN", чтобы строка перестала считаться просроченной
                await self._db.execute(
                    "UPDATE alert_routes SET outcome_2eta_net_pct = ? WHERE alert_id = ? AND route_key = ?",
                    (value if value is not None else "NaN", alert_id, route_key))

    async def set_feedback(self, alert_id: int, ok: bool) -> None:
        async with write_tx(self._db):
            await self._db.execute("UPDATE alerts SET feedback = ? WHERE id = ?", (int(ok), alert_id))

    async def precision_since(self, since: float) -> tuple[int, int]:
        rows = await self._db.execute_fetchall(
            "SELECT r.outcome_label AS label FROM alert_routes r JOIN alerts a ON a.id = r.alert_id "
            "WHERE r.rank = 0 AND a.confidence = 'HIGH' AND r.outcome_label IS NOT NULL "
            "AND a.sent_at >= ?", (since,),
        )
        labels = [r["label"] for r in rows]
        return sum(1 for label in labels if label == "✅"), len(labels)

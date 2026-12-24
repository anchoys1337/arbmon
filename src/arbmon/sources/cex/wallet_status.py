from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from typing import TypedDict

from arbmon.core.clock import Clock
from arbmon.core.models import (
    EdgeStatus,
    EventKind,
    NetworkKey,
    NetworkState,
    RawNetworkRow,
    StatusEvent,
)
from arbmon.registry.addresses import contracts_equal

_DAY_S = 86_400.0
_MIN_ROWS_FOR_RELIABILITY = 50
_OPENED = {"deposit": EventKind.DEPOSIT_OPENED, "withdraw": EventKind.WITHDRAW_OPENED}
_CLOSED = {"deposit": EventKind.DEPOSIT_CLOSED, "withdraw": EventKind.WITHDRAW_CLOSED}
_DEGRADED = {"deposit": EventKind.DEPOSIT_DEGRADED, "withdraw": EventKind.WITHDRAW_DEGRADED}


class _EventBase(TypedDict):
    exchange: str
    at: float
    currency_id: str
    network_code: str
    during_downtime: bool


def _combine(coin: bool | None, network: bool | None, degraded: bool) -> EdgeStatus:
    if coin is False or network is False:
        return EdgeStatus.CLOSED
    if network is None:
        return EdgeStatus.UNKNOWN
    return EdgeStatus.DEGRADED if degraded else EdgeStatus.OPEN


def normalize_row(
    row: RawNetworkRow, *, deposit_unreliable: bool = False, withdraw_unreliable: bool = False
) -> NetworkState:
    deposit = (
        EdgeStatus.UNKNOWN if deposit_unreliable
        else _combine(row.coin_deposit, row.deposit, row.deposit_degraded)
    )
    withdraw = (
        EdgeStatus.UNKNOWN if withdraw_unreliable
        else _combine(row.coin_withdraw, row.withdraw, row.withdraw_degraded)
    )
    return NetworkState(
        deposit=deposit, withdraw=withdraw, contract=row.contract,
        withdraw_fee_fixed=row.withdraw_fee_fixed, withdraw_fee_pct=row.withdraw_fee_pct,
        withdraw_min=row.withdraw_min, withdraw_max=row.withdraw_max,
        deposit_min=row.deposit_min, confirmations=row.confirmations, raw_status=row.raw_status,
    )


def _same_contract(a: str | None, b: str | None) -> bool:
    return (a is None and b is None) or contracts_equal(a, b)


def _same_status(a: NetworkState, b: NetworkState) -> bool:
    return a.deposit == b.deposit and a.withdraw == b.withdraw and _same_contract(a.contract, b.contract)


class WalletStatusTracker:
    def __init__(
        self,
        clock: Clock,
        *,
        confirm_polls: int = 2,
        mass_flip_pct: Decimal = Decimal(20),
        mass_flip_min_keys: int = 50,
        unreliable_pct: Decimal = Decimal(98),
    ) -> None:
        self._clock = clock
        self._confirm_polls = confirm_polls
        self._mass_flip_pct = mass_flip_pct
        self._mass_flip_min_keys = mass_flip_min_keys
        self._unreliable_pct = unreliable_pct
        self._confirmed: dict[NetworkKey, NetworkState] = {}
        self._pending: dict[NetworkKey, tuple[NetworkState, int]] = {}
        self._flaps: dict[NetworkKey, deque[float]] = {}
        self._unstable: dict[str, int] = {}
        self._last_observed: dict[str, dict[NetworkKey, NetworkState]] = {}
        self._unreliable_flags: set[tuple[str, str]] = set()
        self._baselined: set[str] = set()
        self._after_load: set[str] = set()

    # --- хуки сохранения ---
    def load(
        self,
        confirmed: Mapping[NetworkKey, NetworkState],
        pending: Mapping[NetworkKey, tuple[NetworkState, int]],
        flap_times: Mapping[NetworkKey, list[float]],
        unstable: Mapping[str, int],
    ) -> None:
        self._confirmed.update(confirmed)
        self._pending.update(pending)
        for key, times in flap_times.items():
            self._flaps[key] = deque(sorted(times))
        self._unstable.update(unstable)
        exchanges = {k.exchange for k in confirmed}
        self._baselined |= exchanges
        self._after_load |= exchanges

    def export(
        self, exchange: str
    ) -> tuple[dict[NetworkKey, NetworkState], dict[NetworkKey, tuple[NetworkState, int]]]:
        return (
            {k: v for k, v in self._confirmed.items() if k.exchange == exchange},
            {k: v for k, v in self._pending.items() if k.exchange == exchange},
        )

    def unstable(self) -> dict[str, int]:
        return dict(self._unstable)

    # --- запросы ---
    def state_for(self, key: NetworkKey) -> NetworkState | None:
        return self._confirmed.get(key)

    def pending_for(self, key: NetworkKey) -> NetworkState | None:
        # верификатору нужно видеть закрытие ещё до того, как второй опрос его подтвердит
        pending = self._pending.get(key)
        return pending[0] if pending is not None else None

    def states(self) -> Mapping[NetworkKey, NetworkState]:
        return self._confirmed

    def is_unstable(self, exchange: str) -> bool:
        return exchange in self._unstable

    def flaps_24h(self, key: NetworkKey, now: float) -> int:
        return sum(1 for t in self._flaps.get(key, ()) if t >= now - _DAY_S)

    def last_change_at(self, key: NetworkKey) -> float | None:
        # подтверждённые переходы открыто/закрыто; история хранится примерно сутки (восстанавливается при старте)
        times = self._flaps.get(key)
        return times[-1] if times else None

    # --- основной вход ---
    def apply(self, exchange: str, rows: list[RawNetworkRow]) -> list[StatusEvent]:
        now = self._clock.now()
        events: list[StatusEvent] = []
        dep_bad = self._check_reliability(exchange, rows, "deposit", now, events)
        wd_bad = self._check_reliability(exchange, rows, "withdraw", now, events)
        observed = {
            row.key: normalize_row(row, deposit_unreliable=dep_bad, withdraw_unreliable=wd_bad)
            for row in rows
        }
        if exchange not in self._baselined:
            self._confirmed.update(observed)
            self._baselined.add(exchange)
            self._last_observed[exchange] = observed
            return events

        during_downtime = exchange in self._after_load
        self._after_load.discard(exchange)
        known = [k for k in self._confirmed if k.exchange == exchange]
        for key in known:
            if key not in observed:
                old = self._confirmed[key]
                observed[key] = replace(old, deposit=EdgeStatus.UNKNOWN, withdraw=EdgeStatus.UNKNOWN)

        if exchange in self._unstable:
            events.extend(self._handle_unstable(exchange, observed, now))
            return events

        changed = sum(
            1 for k in known
            if (self._confirmed[k].deposit, self._confirmed[k].withdraw)
            != (observed[k].deposit, observed[k].withdraw)
        )
        if len(known) >= self._mass_flip_min_keys and changed * 100 > self._mass_flip_pct * len(known):
            self._unstable[exchange] = 0
            self._last_observed[exchange] = observed
            self._drop_pending(exchange)
            events.append(StatusEvent(
                kind=EventKind.MASS_FLIP, exchange=exchange, at=now,
                detail=(f"{changed} из {len(known)} сетей сменились за один опрос — похоже на техработы; "
                        "поштучных событий не будет, пока статусы не устоятся"),
            ))
            return events

        for key, new in observed.items():
            events.extend(self._process_key(key, new, now, during_downtime))
        self._last_observed[exchange] = observed
        return events

    # --- внутреннее ---
    def _check_reliability(
        self, exchange: str, rows: list[RawNetworkRow], flag: str, now: float,
        events: list[StatusEvent],
    ) -> bool:
        values = [getattr(r, flag) for r in rows if getattr(r, flag) is not None]
        bad = (
            len(values) >= _MIN_ROWS_FOR_RELIABILITY
            and sum(1 for v in values if v is False) * 100 >= self._unreliable_pct * len(values)
        )
        marker = (exchange, flag)
        if bad and marker not in self._unreliable_flags:
            self._unreliable_flags.add(marker)
            events.append(StatusEvent(
                kind=EventKind.FLAG_UNRELIABLE, exchange=exchange, at=now,
                detail=(f"флаг {'депозита' if flag == 'deposit' else 'вывода'} закрыт на ≥ "
                        f"{self._unreliable_pct}% строк — флаг недостоверен, статус считается UNKNOWN"),
            ))
        elif not bad:
            self._unreliable_flags.discard(marker)
        return bad

    def _handle_unstable(
        self, exchange: str, observed: dict[NetworkKey, NetworkState], now: float
    ) -> list[StatusEvent]:
        previous = self._last_observed.get(exchange, {})
        changed = sum(
            1 for k, v in observed.items()
            if k not in previous or (previous[k].deposit, previous[k].withdraw) != (v.deposit, v.withdraw)
        )
        stable = changed * 100 <= self._mass_flip_pct * max(len(observed), 1)
        self._unstable[exchange] = self._unstable[exchange] + 1 if stable else 0
        self._last_observed[exchange] = observed
        if self._unstable[exchange] < self._confirm_polls:
            return []
        for key, state in observed.items():
            self._confirmed[key] = state
        self._drop_pending(exchange)
        del self._unstable[exchange]
        return [StatusEvent(kind=EventKind.MASS_FLIP, exchange=exchange, at=now,
                            detail="снова стабильно: статусы приняты без поштучных событий")]

    def _drop_pending(self, exchange: str) -> None:
        self._pending = {k: v for k, v in self._pending.items() if k.exchange != exchange}

    def _process_key(
        self, key: NetworkKey, new: NetworkState, now: float, during_downtime: bool
    ) -> list[StatusEvent]:
        old = self._confirmed.get(key)
        if old is None:
            if new.deposit.usable or new.withdraw.usable:
                return self._confirm(key, None, new, now, during_downtime)
            return self._pend(key, None, new, now, during_downtime)
        if _same_status(old, new):
            self._pending.pop(key, None)
            self._confirmed[key] = new  # комиссии/лимиты могут меняться незаметно
            return []
        opened = any(
            not getattr(old, d).usable and getattr(new, d).usable for d in ("deposit", "withdraw")
        )
        # контракт впервые раскрыт (None -> адрес) — не смена токена: открытие мгновенное; смена одного адреса на другой вместе с открытием ждёт подтверждения (миграция токена)
        if opened and (old.contract is None or _same_contract(old.contract, new.contract)):
            self._pending.pop(key, None)
            return self._confirm(key, old, new, now, during_downtime)
        return self._pend(key, old, new, now, during_downtime)

    def _pend(
        self, key: NetworkKey, old: NetworkState | None, new: NetworkState, now: float,
        during_downtime: bool,
    ) -> list[StatusEvent]:
        candidate = self._pending.get(key)
        count = candidate[1] + 1 if candidate is not None and _same_status(candidate[0], new) else 1
        if count < self._confirm_polls:
            self._pending[key] = (new, count)
            return []
        self._pending.pop(key, None)
        return self._confirm(key, old, new, now, during_downtime)

    def _confirm(
        self, key: NetworkKey, old: NetworkState | None, new: NetworkState, now: float,
        during_downtime: bool,
    ) -> list[StatusEvent]:
        self._confirmed[key] = new
        base: _EventBase = {"exchange": key.exchange, "at": now, "currency_id": key.currency_id,
                            "network_code": key.network_code, "during_downtime": during_downtime}
        events: list[StatusEvent] = []
        if old is None:
            events.append(StatusEvent(kind=EventKind.NEW_NETWORK, detail=new.raw_status, **base))
        elif not _same_contract(old.contract, new.contract):
            events.append(StatusEvent(kind=EventKind.CONTRACT_CHANGED, old=old.contract,
                                      new=new.contract, **base))
        for direction in ("deposit", "withdraw"):
            before = getattr(old, direction) if old is not None else EdgeStatus.UNKNOWN
            after: EdgeStatus = getattr(new, direction)
            if before == after:
                continue
            kind: EventKind | None = None
            if not before.usable and after.usable:
                kind = _OPENED[direction]
            elif after is EdgeStatus.CLOSED:
                kind = _CLOSED[direction]
            elif after is EdgeStatus.DEGRADED:
                kind = _DEGRADED[direction]
            if kind is None:
                continue
            if old is None and kind != _OPENED[direction]:
                continue  # совершенно новая сеть: только openings - это новость, UNKNOWN->CLOSED - нет
            flaps = 0
            if kind in (_OPENED[direction], _CLOSED[direction]):
                flaps = self._record_flap(key, now)
            events.append(StatusEvent(kind=kind, old=before.value, new=after.value,
                                      flaps_24h=flaps, **base))
        return events

    def _record_flap(self, key: NetworkKey, now: float) -> int:
        times = self._flaps.setdefault(key, deque())
        times.append(now)
        while times and times[0] < now - _DAY_S:
            times.popleft()
        return len(times)

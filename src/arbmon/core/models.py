from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any


class EdgeStatus(StrEnum):
    OPEN = "OPEN"
    DEGRADED = "DEGRADED"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"

    @property
    def usable(self) -> bool:
        return self in (EdgeStatus.OPEN, EdgeStatus.DEGRADED)


@dataclass(frozen=True, slots=True)
class NetworkKey:
    exchange: str
    currency_id: str
    network_code: str

    def serialize(self) -> str:
        return f"{self.exchange}|{self.currency_id}|{self.network_code}"

    @classmethod
    def parse(cls, raw: str) -> NetworkKey:
        exchange, currency_id, network_code = raw.split("|", 2)
        return cls(exchange, currency_id, network_code)


@dataclass(frozen=True, slots=True)
class RawNetworkRow:
    exchange: str
    currency_id: str
    network_code: str
    contract: str | None
    deposit: bool | None  # Биржа не сообщила
    withdraw: bool | None
    coin_deposit: bool | None = None
    coin_withdraw: bool | None = None
    deposit_degraded: bool = False
    withdraw_degraded: bool = False
    withdraw_fee_fixed: Decimal | None = None
    withdraw_fee_pct: Decimal = Decimal(0)  # доля: 0.001 = 0.1 %
    withdraw_min: Decimal | None = None
    withdraw_max: Decimal | None = None
    deposit_min: Decimal | None = None
    confirmations: int | None = None
    raw_status: str = ""

    @property
    def key(self) -> NetworkKey:
        return NetworkKey(self.exchange, self.currency_id, self.network_code)


_DECIMAL_FIELDS = (
    "withdraw_fee_fixed", "withdraw_fee_pct", "withdraw_min", "withdraw_max", "deposit_min",
)


@dataclass(frozen=True, slots=True)
class NetworkState:
    deposit: EdgeStatus
    withdraw: EdgeStatus
    contract: str | None  # исходное значение от биржи; нормализуется позже с семейством цепи
    withdraw_fee_fixed: Decimal | None = None
    withdraw_fee_pct: Decimal = Decimal(0)
    withdraw_min: Decimal | None = None
    withdraw_max: Decimal | None = None
    deposit_min: Decimal | None = None
    confirmations: int | None = None
    raw_status: str = ""

    def to_json(self) -> str:
        data: dict[str, Any] = asdict(self)
        for name in _DECIMAL_FIELDS:
            if data[name] is not None:
                data[name] = str(data[name])
        data["deposit"] = self.deposit.value
        data["withdraw"] = self.withdraw.value
        return json.dumps(data, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> NetworkState:
        data = json.loads(raw)
        for name in _DECIMAL_FIELDS:
            if data.get(name) is not None:
                data[name] = Decimal(data[name])
        data["deposit"] = EdgeStatus(data["deposit"])
        data["withdraw"] = EdgeStatus(data["withdraw"])
        return cls(**data)


class EventKind(StrEnum):
    DEPOSIT_OPENED = "DEPOSIT_OPENED"
    WITHDRAW_OPENED = "WITHDRAW_OPENED"
    DEPOSIT_CLOSED = "DEPOSIT_CLOSED"
    WITHDRAW_CLOSED = "WITHDRAW_CLOSED"
    DEPOSIT_DEGRADED = "DEPOSIT_DEGRADED"
    WITHDRAW_DEGRADED = "WITHDRAW_DEGRADED"
    CONTRACT_CHANGED = "CONTRACT_CHANGED"
    NEW_NETWORK = "NEW_NETWORK"
    MASS_FLIP = "MASS_FLIP"
    FLAG_UNRELIABLE = "FLAG_UNRELIABLE"
    NEW_LISTING = "NEW_LISTING"


@dataclass(frozen=True, slots=True)
class StatusEvent:
    kind: EventKind
    exchange: str
    at: float
    currency_id: str | None = None
    network_code: str | None = None
    old: str | None = None
    new: str | None = None
    flaps_24h: int = 0
    during_downtime: bool = False
    detail: str = ""

    @property
    def key(self) -> NetworkKey | None:
        if self.currency_id is None or self.network_code is None:
            return None
        return NetworkKey(self.exchange, self.currency_id, self.network_code)


@dataclass(frozen=True, slots=True)
class Listing:
    exchange: str
    symbol: str  # унифицированный, например "ONE/USDT"
    base_id: str  # ID базовой валюты в формате биржи, связывает с RawNetworkRow.currency_id
    quote: str
    taker_fee: Decimal
    active: bool
    unit_multiplier: int  # токенов на 1 единицу листинга (1000SATS -> 1000)
    first_seen_at: float


@dataclass(frozen=True, slots=True)
class TopOfBook:
    exchange: str
    symbol: str
    bid: Decimal | None
    ask: Decimal | None
    quote_volume_24h: Decimal | None
    observed_at: float

    @property
    def mid(self) -> Decimal | None:
        if self.bid is None or self.ask is None:
            return None
        return (self.bid + self.ask) / 2


Level = tuple[Decimal, Decimal]  # (цена, количество) в единицах листинга


@dataclass(frozen=True, slots=True)
class OrderBook:
    exchange: str
    symbol: str
    bids: tuple[Level, ...]  # лучшие (максимальные) первыми
    asks: tuple[Level, ...]  # лучшие (минимальные) первыми
    observed_at: float

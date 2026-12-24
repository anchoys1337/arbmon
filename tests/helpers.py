from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from arbmon.config import AppConfig, load_config
from arbmon.core.clock import FakeClock
from arbmon.core.models import Listing, RawNetworkRow
from arbmon.engine.state import MarketState
from arbmon.sources.cex.wallet_status import WalletStatusTracker

REPO = Path(__file__).resolve().parents[1]
USDT_ETH = "0xdac17f958d2ee523a2206206994597c13d831ec7"
ONE = "0x799a4202c12ca952cb311598a024c80ed371a41e"


def config() -> AppConfig:
    return load_config(REPO / "config" / "config.yaml")


def usdt_row(ex: str, code: str = "ETH") -> RawNetworkRow:
    return RawNetworkRow(exchange=ex, currency_id="USDT", network_code=code, contract=USDT_ETH,
                         deposit=True, withdraw=True)


def one_row(ex: str, dep: bool = True, wd: bool = True, contract: str = ONE,
            cur: str = "ONE", code: str = "ETH", **extra: Any) -> RawNetworkRow:
    return RawNetworkRow(exchange=ex, currency_id=cur, network_code=code, contract=contract,
                         deposit=dep, withdraw=wd, **extra)


def listing(ex: str, symbol: str = "ONE/USDT", base: str = "ONE", unit: int = 1,
            first_seen: float = 0.0) -> Listing:
    return Listing(ex, symbol, base, "USDT", Decimal("0.001"), True, unit, first_seen)


def make_state(clock: FakeClock, rows: dict[str, list[RawNetworkRow]]) -> MarketState:
    """Состояние с применённым базовым набором строк кошелька и свежим временем опроса кошельков."""
    tracker = WalletStatusTracker(clock)
    state = MarketState(config(), tracker)
    for ex, ex_rows in rows.items():
        tracker.apply(ex, ex_rows)
        state.update_rows(ex, ex_rows)
        state.mark_wallet_polled(ex, clock.now())
    return state


def ticker(bid: str, ask: str, volume: str = "50000") -> dict[str, Any]:
    return {"bid": float(bid), "ask": float(ask), "quoteVolume": float(volume)}

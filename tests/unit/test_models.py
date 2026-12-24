from __future__ import annotations

from decimal import Decimal

from arbmon.core.models import (
    EdgeStatus,
    EventKind,
    NetworkKey,
    NetworkState,
    RawNetworkRow,
    StatusEvent,
    TopOfBook,
)


def test_network_key_roundtrip() -> None:
    key = NetworkKey("binance", "ONE", "ETH")
    assert NetworkKey.parse(key.serialize()) == key


def test_edge_status_usable() -> None:
    assert EdgeStatus.OPEN.usable and EdgeStatus.DEGRADED.usable
    assert not EdgeStatus.CLOSED.usable and not EdgeStatus.UNKNOWN.usable


def test_network_state_json_roundtrip_keeps_decimals() -> None:
    state = NetworkState(
        deposit=EdgeStatus.OPEN, withdraw=EdgeStatus.CLOSED, contract="0xAbC",
        withdraw_fee_fixed=Decimal("1.25"), withdraw_fee_pct=Decimal("0.001"),
        withdraw_min=None, withdraw_max=Decimal("500000"), deposit_min=None,
        confirmations=12, raw_status="dep=1 wd=0",
    )
    assert NetworkState.from_json(state.to_json()) == state


def test_raw_row_key_and_event_key() -> None:
    row = RawNetworkRow(exchange="mexc", currency_id="ONE", network_code="ERC20",
                        contract=None, deposit=True, withdraw=None)
    assert row.key == NetworkKey("mexc", "ONE", "ERC20")
    ev = StatusEvent(kind=EventKind.MASS_FLIP, exchange="gate", at=1.0)
    assert ev.key is None


def test_top_of_book_mid() -> None:
    tob = TopOfBook("mexc", "ONE/USDT", Decimal("1"), Decimal("3"), None, 0.0)
    assert tob.mid == Decimal("2")
    assert TopOfBook("mexc", "ONE/USDT", None, Decimal("3"), None, 0.0).mid is None

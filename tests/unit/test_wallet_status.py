from __future__ import annotations

from dataclasses import replace

from arbmon.core.clock import FakeClock
from arbmon.core.models import EdgeStatus, EventKind, NetworkKey, NetworkState, RawNetworkRow
from arbmon.sources.cex.wallet_status import WalletStatusTracker, normalize_row

C1 = "0x1217bfe6c773eec6cc4a38b5dc45b92292b6e189"
C2 = "0x2217bfe6c773eec6cc4a38b5dc45b92292b6e189"


def r(cur: str = "ONE", code: str = "ETH", dep: bool | None = True, wd: bool | None = True,
      contract: str = C1, ex: str = "binance") -> RawNetworkRow:
    return RawNetworkRow(exchange=ex, currency_id=cur, network_code=code, contract=contract,
                         deposit=dep, withdraw=wd)


def filler(n: int, dep: bool = True) -> list[RawNetworkRow]:
    return [r(cur=f"T{i}", dep=dep) for i in range(n)]


def kinds(events) -> list[EventKind]:  # type: ignore[no-untyped-def]
    return [e.kind for e in events]


def test_normalize_row_combines_coin_and_network_flags() -> None:
    assert normalize_row(r(dep=True)).deposit is EdgeStatus.OPEN
    assert normalize_row(r(dep=None)).deposit is EdgeStatus.UNKNOWN
    assert normalize_row(replace(r(dep=True), coin_deposit=False)).deposit is EdgeStatus.CLOSED
    assert normalize_row(replace(r(wd=True), withdraw_degraded=True)).withdraw is EdgeStatus.DEGRADED
    assert normalize_row(r(wd=False), withdraw_unreliable=True).withdraw is EdgeStatus.UNKNOWN


def test_first_poll_is_silent_baseline() -> None:
    t = WalletStatusTracker(FakeClock())
    assert t.apply("binance", [r(dep=False)]) == []
    assert t.state_for(NetworkKey("binance", "ONE", "ETH")).deposit is EdgeStatus.CLOSED  # type: ignore[union-attr]


def test_opening_is_immediate_with_flap_count() -> None:
    t = WalletStatusTracker(FakeClock())
    t.apply("binance", [r(dep=False)])
    events = t.apply("binance", [r(dep=True)])
    assert kinds(events) == [EventKind.DEPOSIT_OPENED]
    assert events[0].flaps_24h == 1 and events[0].old == "CLOSED" and events[0].new == "OPEN"


def test_closing_needs_two_polls_and_flap_back_is_silent() -> None:
    t = WalletStatusTracker(FakeClock())
    t.apply("binance", [r(dep=True)])
    assert t.apply("binance", [r(dep=False)]) == []
    assert t.apply("binance", [r(dep=True)]) == []  # вернулось: pending очищено
    assert t.apply("binance", [r(dep=False)]) == []
    assert kinds(t.apply("binance", [r(dep=False)])) == [EventKind.DEPOSIT_CLOSED]


def test_missing_row_becomes_unknown_after_two_polls_without_chat_event() -> None:
    t = WalletStatusTracker(FakeClock())
    t.apply("binance", [r(), r(cur="TWO")])
    assert t.apply("binance", [r(cur="TWO")]) == []
    assert t.apply("binance", [r(cur="TWO")]) == []
    state = t.state_for(NetworkKey("binance", "ONE", "ETH"))
    assert state is not None and state.deposit is EdgeStatus.UNKNOWN


def test_mass_flip_then_silent_rebaseline() -> None:
    t = WalletStatusTracker(FakeClock())
    t.apply("gate", [replace(x, exchange="gate") for x in filler(60)])
    flipped = [replace(x, exchange="gate") for x in filler(20, dep=False) + filler(60)[20:]]
    events = t.apply("gate", flipped)
    assert kinds(events) == [EventKind.MASS_FLIP] and t.is_unstable("gate")
    assert "20 из 60" in events[0].detail and "техработы" in events[0].detail
    assert t.apply("gate", flipped) == []
    events = t.apply("gate", flipped)
    assert kinds(events) == [EventKind.MASS_FLIP] and "снова стабильн" in events[0].detail
    assert not t.is_unstable("gate")
    assert t.state_for(NetworkKey("gate", "T0", "ETH")).deposit is EdgeStatus.CLOSED  # type: ignore[union-attr]


def test_unreliable_withdraw_flag_is_unknown() -> None:
    t = WalletStatusTracker(FakeClock())
    rows = [replace(x, exchange="bitget", withdraw=False) for x in filler(60)]
    events = t.apply("bitget", rows)
    assert kinds(events) == [EventKind.FLAG_UNRELIABLE]
    assert "флаг вывода" in events[0].detail and "UNKNOWN" in events[0].detail
    state = t.state_for(NetworkKey("bitget", "T0", "ETH"))
    assert state is not None and state.withdraw is EdgeStatus.UNKNOWN
    assert state.deposit is EdgeStatus.OPEN


def test_contract_change_needs_two_polls() -> None:
    t = WalletStatusTracker(FakeClock())
    t.apply("binance", [r(contract=C1)])
    assert t.apply("binance", [r(contract=C2)]) == []
    assert t.state_for(NetworkKey("binance", "ONE", "ETH")).contract == C1  # type: ignore[union-attr]
    events = t.apply("binance", [r(contract=C2)])
    assert kinds(events) == [EventKind.CONTRACT_CHANGED]
    assert (events[0].old, events[0].new) == (C1, C2)


def test_new_open_network_is_immediate() -> None:
    t = WalletStatusTracker(FakeClock())
    t.apply("binance", [r()])
    events = t.apply("binance", [r(), r(code="BSC", wd=False)])
    assert kinds(events) == [EventKind.NEW_NETWORK, EventKind.DEPOSIT_OPENED]


def test_events_after_load_are_marked_during_downtime() -> None:
    t = WalletStatusTracker(FakeClock())
    key = NetworkKey("binance", "ONE", "ETH")
    closed = NetworkState(EdgeStatus.CLOSED, EdgeStatus.OPEN, C1)
    t.load({key: closed}, {}, {}, {})
    events = t.apply("binance", [r(dep=True)])
    assert kinds(events) == [EventKind.DEPOSIT_OPENED] and events[0].during_downtime
    assert not t.apply("binance", [r(dep=True)])  # второй опрос: ничего нового


def test_opening_with_revealed_contract_is_immediate() -> None:
    t = WalletStatusTracker(FakeClock())
    key = NetworkKey("binance", "ONE", "ETH")
    t.apply("binance", [replace(r(dep=False), contract=None)])
    events = t.apply("binance", [r(dep=True)])
    assert kinds(events) == [EventKind.CONTRACT_CHANGED, EventKind.DEPOSIT_OPENED]
    assert t.state_for(key).contract == C1  # type: ignore[union-attr]


def test_opening_with_changed_contract_still_waits() -> None:
    t = WalletStatusTracker(FakeClock())
    key = NetworkKey("binance", "ONE", "ETH")
    t.apply("binance", [r(dep=False, contract=C1)])
    assert t.apply("binance", [r(dep=True, contract=C2)]) == []
    assert t.state_for(key).contract == C1  # type: ignore[union-attr]
    events = t.apply("binance", [r(dep=True, contract=C2)])
    assert kinds(events) == [EventKind.CONTRACT_CHANGED, EventKind.DEPOSIT_OPENED]
    assert t.state_for(key).contract == C2  # type: ignore[union-attr]

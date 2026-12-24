from __future__ import annotations

from pathlib import Path
from typing import Any

from arbmon.core.clock import FakeClock
from arbmon.core.models import EventKind, StatusEvent
from arbmon.recorder.recorder import RecordingSink
from arbmon.sources.cex.pollers import WalletPoller, restore_tracker
from arbmon.sources.cex.wallet_status import WalletStatusTracker
from arbmon.storage.db import connect, migrate
from arbmon.storage.repositories import NetworkStateRepo

C = "0x1217bfe6c773eec6cc4a38b5dc45b92292b6e189"


def gate_payload(deposit_disabled: bool) -> list[dict[str, Any]]:
    return [{"currency": "ONE", "delisted": False, "chains": [
        {"name": "ETH", "addr": C, "deposit_disabled": deposit_disabled,
         "withdraw_disabled": False, "withdraw_delayed": False}]}]


class FakeGate:
    id = "gate"

    def __init__(self) -> None:
        self.payload = gate_payload(deposit_disabled=True)

    async def public_spot_get_currencies(self, params: dict[str, Any]) -> Any:
        return self.payload


async def test_poll_persists_and_forwards_events(tmp_path: Path) -> None:
    clock = FakeClock()
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = NetworkStateRepo(db)
    got: list[StatusEvent] = []

    async def on_events(events: list[StatusEvent]) -> None:
        got.extend(events)

    polled: list[str] = []
    ex = FakeGate()
    poller = WalletPoller(ex, WalletStatusTracker(clock), repo, RecordingSink(tmp_path / "rec", clock),
                          clock, on_events=on_events, on_polled=lambda e, t: polled.append(e))
    assert await poller.poll_once() == []
    ex.payload = gate_payload(deposit_disabled=False)
    events = await poller.poll_once()
    assert [e.kind for e in events] == [EventKind.DEPOSIT_OPENED]
    assert got == events and polled == ["gate", "gate"]
    stored = await db.execute_fetchall("SELECT kind FROM status_events")
    assert [r["kind"] for r in stored] == ["DEPOSIT_OPENED"]

    # Перезагрузка: новый трекер восстановленный из БД видит переход downtime как реальное событие.
    ex.payload = gate_payload(deposit_disabled=True)
    restarted = WalletStatusTracker(clock)
    await restore_tracker(restarted, NetworkStateRepo(db), now=clock.now())
    poller2 = WalletPoller(ex, restarted, NetworkStateRepo(db), RecordingSink(tmp_path / "rec", clock),
                           clock, on_events=on_events)
    assert await poller2.poll_once() == []  # закрытие нужно два опроса
    closed = await poller2.poll_once()
    assert [e.kind for e in closed] == [EventKind.DEPOSIT_CLOSED]
    await db.close()

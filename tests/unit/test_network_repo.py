from __future__ import annotations

import asyncio
from pathlib import Path

from arbmon.core.models import EdgeStatus, EventKind, NetworkKey, NetworkState, StatusEvent
from arbmon.storage.db import connect, migrate, write_lock
from arbmon.storage.repositories import NetworkStateRepo

K = NetworkKey("binance", "ONE", "ETH")
S_OPEN = NetworkState(EdgeStatus.OPEN, EdgeStatus.OPEN, "0xabc")
S_CLOSED = NetworkState(EdgeStatus.CLOSED, EdgeStatus.OPEN, "0xabc")


async def test_roundtrip_states_events_flags(tmp_path: Path) -> None:
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = NetworkStateRepo(db)
    await repo.save_exchange("binance", {K: S_OPEN}, {K: (S_CLOSED, 1)}, now=10.0)
    await repo.insert_events([
        StatusEvent(kind=EventKind.DEPOSIT_OPENED, exchange="binance", at=100.0,
                    currency_id="ONE", network_code="ETH", old="CLOSED", new="OPEN", flaps_24h=1),
        StatusEvent(kind=EventKind.MASS_FLIP, exchange="gate", at=100.0),
    ])
    await repo.save_unstable({"gate": 1}, now=10.0)

    fresh = NetworkStateRepo(db)
    confirmed, pending = await fresh.load()
    assert confirmed == {K: S_OPEN} and pending == {K: (S_CLOSED, 1)}
    assert await fresh.load_flap_times(since=50.0) == {K: [100.0]}
    assert await fresh.load_flap_times(since=150.0) == {}
    assert await fresh.load_unstable() == {"gate": 1}
    await db.close()


async def test_save_writes_only_changes(tmp_path: Path) -> None:
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = NetworkStateRepo(db)
    await repo.save_exchange("binance", {K: S_OPEN}, {}, now=1.0)
    await repo.save_exchange("binance", {K: S_OPEN}, {}, now=2.0)  # неизменный -> нет записи
    rows = await db.execute_fetchall("SELECT updated_at FROM network_states")
    assert [r["updated_at"] for r in rows] == [1.0]
    await db.close()


async def test_concurrent_save_unstable_does_not_collide(tmp_path: Path) -> None:
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = NetworkStateRepo(db)
    await asyncio.gather(
        repo.save_unstable({"gate": 1}, 1.0),
        repo.save_unstable({"gate": 1}, 2.0),
    )
    unstable = await repo.load_unstable()
    assert unstable == {"gate": 1}
    await db.close()


async def test_save_unstable_removes_stable_exchanges(tmp_path: Path) -> None:
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = NetworkStateRepo(db)
    await repo.save_unstable({"gate": 1}, 1.0)
    await repo.save_unstable({}, 2.0)
    assert await repo.load_unstable() == {}
    await db.close()


async def test_contract_none_round_trips(tmp_path: Path) -> None:
    db = await connect(tmp_path / "t.sqlite3")
    await migrate(db)
    repo = NetworkStateRepo(db)
    state_with_none = NetworkState(EdgeStatus.OPEN, EdgeStatus.OPEN, contract=None)
    await repo.save_exchange("binance", {K: state_with_none}, {}, now=1.0)
    confirmed, _ = await repo.load()
    assert confirmed[K].contract is None
    await db.close()


async def test_write_lock_per_connection(tmp_path: Path) -> None:
    db1 = await connect(tmp_path / "db1.sqlite3")
    db2 = await connect(tmp_path / "db2.sqlite3")
    lock1a = write_lock(db1)
    lock1b = write_lock(db1)
    lock2 = write_lock(db2)
    assert lock1a is lock1b
    assert lock1a is not lock2
    await db1.close()
    await db2.close()

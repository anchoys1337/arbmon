from __future__ import annotations

from pathlib import Path

from arbmon.storage.db import connect, migrate

EXPECTED_TABLES = {
    "network_states", "status_events", "exchange_flags", "listings_seen",
    "route_states", "alerts", "alert_routes", "mutes",
}


async def test_migrate_creates_schema(tmp_path: Path) -> None:
    db = await connect(tmp_path / "sub" / "t.sqlite3")
    try:
        version = await migrate(db)
        assert version == 1
        rows = await db.execute_fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        assert EXPECTED_TABLES <= {r["name"] for r in rows}
        mode = await db.execute_fetchall("PRAGMA journal_mode")
        assert next(iter(mode))[0].lower() == "wal"
    finally:
        await db.close()


async def test_migrate_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite3"
    db = await connect(path)
    await migrate(db)
    await db.close()
    db = await connect(path)
    try:
        assert await migrate(db) == 1
    finally:
        await db.close()


async def test_failed_batch_is_rolled_back_before_another_repository_commits(
    tmp_path: Path,
) -> None:
    import sqlite3

    import pytest

    from arbmon.storage.repositories import MuteRepo, RouteState, RouteStateRepo

    db = await connect(tmp_path / "t.sqlite3")
    try:
        await migrate(db)
        good = RouteState("r1", "binance:ONE", "ACTIVE", 1.0, 1.0, 1.0)
        bad = RouteState("r2", None, "ACTIVE", 1.0, 1.0, 1.0)  # type: ignore[arg-type]
        with pytest.raises(sqlite3.IntegrityError):  # group_key NOT NULL — вторая строка пачки
            await RouteStateRepo(db).upsert([good, bad])
        await MuteRepo(db).mute("base:ONE", 2.0)  # commit другого репозитория на том же соединении
        rows = await db.execute_fetchall("SELECT route_key FROM route_states")
        assert [r["route_key"] for r in rows] == []  # половина пачки не зафиксирована
        mutes = await db.execute_fetchall("SELECT key FROM mutes")
        assert [r["key"] for r in mutes] == ["base:ONE"]
    finally:
        await db.close()

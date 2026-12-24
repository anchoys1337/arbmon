from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_WRITE_LOCKS: weakref.WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = weakref.WeakKeyDictionary()


def write_lock(db: aiosqlite.Connection) -> asyncio.Lock:
    # все репозитории делят одно соединение и одну неявную транзакцию SQLite: commit одного репозитория посреди чужой пачки DELETE/INSERT зафиксировал бы её наполовину
    lock = _WRITE_LOCKS.get(db)
    if lock is None:
        lock = _WRITE_LOCKS[db] = asyncio.Lock()
    return lock


@asynccontextmanager
async def write_tx(db: aiosqlite.Connection) -> AsyncIterator[None]:
    # одна пачка записей = одна транзакция: ошибка посреди пачки откатывает её целиком, иначе
    # оставшиеся в открытой транзакции строки зафиксировал бы следующий commit чужого репозитория
    async with write_lock(db):
        try:
            yield
        except BaseException:
            await db.rollback()
            raise
        await db.commit()


async def connect(path: Path) -> aiosqlite.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    await db.execute("PRAGMA busy_timeout=5000")
    return db


async def migrate(db: aiosqlite.Connection) -> int:
    rows = await db.execute_fetchall("PRAGMA user_version")
    current = int(next(iter(rows))[0])
    for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = int(file.name.split("_", 1)[0])
        if version <= current:
            continue
        sql = file.read_text(encoding="utf-8")
        # Одна транзакция на файл: неполностью примененная миграция никогда не должна быть зафиксирована.
        await db.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        current = version
    return current

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from arbmon.core.clock import Clock

# Специфичные для аккаунта поля балансов (Binance getall возвращает балансы рядом с сетевыми конфигами).
# Квоты вывода/депозита OKX тоже привязаны к аккаунту: по использованной квоте видна история выводов.
_BALANCE_KEYS = frozenset(
    {"free", "locked", "freeze", "withdrawing", "ipoable", "ipoing", "storage",
     "remainAmount", "balance", "available",
     "wdQuota", "usedWdQuota", "depQuotaFixed", "usedDepQuotaFixed", "depQuoteDailyLayer2"}
)


def scrub(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {k: scrub(v) for k, v in payload.items() if k not in _BALANCE_KEYS}
    if isinstance(payload, list):
        return [scrub(v) for v in payload]
    return payload


class RecordingSink:
    def __init__(
        self,
        root: Path,
        clock: Clock,
        *,
        enabled: bool = True,
        sampled_every_s: float = 300.0,
        retention_days: int = 7,
    ) -> None:
        self._root = root
        self._clock = clock
        self._enabled = enabled
        self._sampled_every_s = sampled_every_s
        self._retention_days = retention_days
        self._last_hash: dict[str, str] = {}
        self._last_write: dict[str, float] = {}
        self._source_locks: dict[str, asyncio.Lock] = {}

    async def record(
        self,
        source: str,
        kind: str,
        payload: Any,
        *,
        mode: Literal["on_change", "sampled", "always"],
    ) -> bool:
        if not self._enabled:
            return False
        key = f"{source}:{kind}"
        if mode == "sampled" and self._sampled_too_soon(key):
            return False  # пропущенный сэмпл не стоит сериализации
        # снимок Binance весит мегабайты: scrub + json + sha256 в потоке, иначе они держат event loop
        body, digest = await asyncio.to_thread(_serialize, payload, mode == "on_change")
        # проверки — после await: пока шла сериализация, другой вызов мог записать тот же ключ
        if digest is not None:
            if self._last_hash.get(key) == digest:
                return False
            self._last_hash[key] = digest
        elif mode == "sampled" and self._sampled_too_soon(key):
            return False
        self._last_write[key] = self._clock.monotonic()
        now = self._clock.now()
        day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
        path = self._root / day / f"{source}.jsonl.gz"
        line = f'{{"ts":{now},"source":{json.dumps(source)},"kind":{json.dumps(kind)},"payload":{body}}}\n'

        # Поллеры одной биржи пишут в один файл, а gzip member пишется несколькими write(): без блокировки параллельные to_thread перемешают байты.
        if source not in self._source_locks:
            self._source_locks[source] = asyncio.Lock()
        lock = self._source_locks[source]

        async with lock:
            await asyncio.to_thread(_append_gz, path, line)
        return True

    def _sampled_too_soon(self, key: str) -> bool:
        last = self._last_write.get(key)
        return last is not None and self._clock.monotonic() - last < self._sampled_every_s

    def cleanup(self) -> int:
        if not self._root.exists():
            return 0
        cutoff = datetime.fromtimestamp(self._clock.now(), UTC).date() - timedelta(
            days=self._retention_days
        )
        removed = 0
        for child in self._root.iterdir():
            try:
                day = datetime.strptime(child.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if child.is_dir() and day < cutoff:
                shutil.rmtree(child)
                removed += 1
        return removed


def _serialize(payload: Any, with_digest: bool) -> tuple[str, str | None]:
    body = json.dumps(scrub(payload), sort_keys=True, default=str, separators=(",", ":"))
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest() if with_digest else None
    return body, digest


def _append_gz(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # "at" добавляет новый gzip member; читатели прозрачно обрабатывают многочленные файлы.
    with gzip.open(path, "at", encoding="utf-8") as fh:
        fh.write(line)


def read_records(path: Path) -> Iterator[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from arbmon.recorder.recorder import scrub
from arbmon.sources.cex.client import fetch_currencies_raw, make_exchange

ExchangeFactory = Callable[[str, Mapping[str, str]], Any]


async def capture_fixture(
    exchange_id: str,
    credentials: Mapping[str, str],
    out_dir: Path,
    *,
    exchange_factory: ExchangeFactory = make_exchange,
) -> Path:
    ex = exchange_factory(exchange_id, credentials)
    try:
        raw = await fetch_currencies_raw(ex)
    finally:
        await ex.close()

    def _write_fixture() -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{exchange_id}_currencies.json"
        out.write_text(json.dumps(scrub(raw), indent=1, ensure_ascii=False), encoding="utf-8")
        return out

    return await asyncio.to_thread(_write_fixture)

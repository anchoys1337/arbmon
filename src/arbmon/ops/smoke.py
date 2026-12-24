from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from arbmon.logs import redact_error
from arbmon.sources.cex.client import can_fetch_currencies, fetch_currencies_raw, make_exchange

ExchangeFactory = Callable[[str, Mapping[str, str]], Any]


@dataclass(frozen=True, slots=True)
class SmokeResult:
    exchange: str
    public_ok: bool
    public_error: str
    currencies_ok: bool | None  # None = пропущен (приватный endpoint без ключей)
    currencies_error: str


async def smoke_exchange(
    exchange_id: str,
    credentials: Mapping[str, str],
    *,
    exchange_factory: ExchangeFactory = make_exchange,
) -> SmokeResult:
    public_ok, public_error = True, ""
    currencies_ok: bool | None = None
    currencies_error = ""
    try:
        ex = exchange_factory(exchange_id, credentials)
    except Exception as exc:
        return SmokeResult(exchange_id, False, redact_error(exc), None, "")
    try:
        try:
            await ex.load_markets()
        except Exception as exc:
            public_ok, public_error = False, redact_error(exc)
        if can_fetch_currencies(exchange_id, credentials):
            try:
                await fetch_currencies_raw(ex)
                currencies_ok = True
            except Exception as exc:
                currencies_ok, currencies_error = False, redact_error(exc)
    finally:
        await ex.close()
    return SmokeResult(exchange_id, public_ok, public_error, currencies_ok, currencies_error)


def format_smoke(results: Sequence[SmokeResult]) -> str:
    lines = []
    for r in results:
        public = "OK" if r.public_ok else f"FAIL ({r.public_error})"
        if r.currencies_ok is None:
            cur = "skipped (no keys)"
        else:
            cur = "OK" if r.currencies_ok else f"FAIL ({r.currencies_error})"
        lines.append(f"{r.exchange:<8} public={public:<40} currencies={cur}")
    return "\n".join(lines)


def smoke_exit_code(results: Sequence[SmokeResult]) -> int:
    bad = any(not r.public_ok or r.currencies_ok is False for r in results)
    return 1 if bad else 0

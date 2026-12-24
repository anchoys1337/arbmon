from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from arbmon.core.models import Listing
from arbmon.registry.units import prefix_multiplier
from arbmon.sources.cex.parsers import to_decimal

QUOTES = ("USDT", "USDC")
DEFAULT_TAKER = Decimal("0.001")  # консервативно, когда ccxt не знает тариф


def listings_from_markets(
    exchange_id: str,
    markets: Mapping[str, Mapping[str, Any]],
    *,
    unit_overrides: Mapping[str, int],
    first_seen: Mapping[str, float],
    now: float,
) -> dict[str, Listing]:
    # id валют бирж сравниваются через casefold: ключ override в другом регистре иначе молча не применится и множитель единиц будет неверным
    overrides = {k.casefold(): v for k, v in unit_overrides.items()}
    out: dict[str, Listing] = {}
    for symbol, m in markets.items():
        if not m.get("spot") or m.get("quote") not in QUOTES:
            continue
        base_id = str(m.get("baseId") or m.get("base"))
        taker = to_decimal(m.get("taker"))
        out[symbol] = Listing(
            exchange=exchange_id,
            symbol=symbol,
            base_id=base_id,
            quote=str(m["quote"]),
            taker_fee=DEFAULT_TAKER if taker is None else taker,
            active=m.get("active") is not False,  # ccxt использует None для "неизвестного"
            unit_multiplier=overrides.get(base_id.casefold(), prefix_multiplier(base_id)),
            first_seen_at=first_seen.get(symbol, now),
        )
    return out

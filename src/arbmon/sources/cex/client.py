from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import ccxt.async_support as ccxt_async

# Проверено для ccxt 4.5.84 python/ccxt/abstract/*.py (2026-09-25).
CURRENCY_ENDPOINTS: dict[str, str] = {
    "binance": "sapi_get_capital_config_getall",
    "mexc": "spot_private_get_capital_config_getall",
    "bybit": "private_get_v5_asset_coin_query_info",
    "okx": "private_get_asset_currencies",
    "gate": "public_spot_get_currencies",
    "bitget": "public_spot_get_v2_spot_public_coins",
    "kucoin": "public_get_currencies",
    "htx": "v2public_get_reference_currencies",
}
PRIVATE_CURRENCY_ENDPOINT = frozenset({"binance", "mexc", "bybit", "okx"})


def make_exchange(exchange_id: str, credentials: Mapping[str, str]) -> Any:
    exchange_cls = getattr(ccxt_async, exchange_id)
    config: dict[str, Any] = {
        "enableRateLimit": True,
        "timeout": 15_000,
        # Подписанные запросы падают при дрейфе часов VPS; ccxt корректирует смещение сам.
        "options": {"adjustForTimeDifference": True, "defaultType": "spot"},
    }
    config.update(credentials)
    return exchange_cls(config)


def can_fetch_currencies(exchange_id: str, credentials: Mapping[str, str]) -> bool:
    return exchange_id not in PRIVATE_CURRENCY_ENDPOINT or bool(credentials)


async def fetch_currencies_raw(ex: Any) -> Any:
    method = getattr(ex, CURRENCY_ENDPOINTS[ex.id])
    return await method({})

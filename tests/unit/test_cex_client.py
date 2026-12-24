from __future__ import annotations

import pytest

from arbmon.sources.cex.client import (
    CURRENCY_ENDPOINTS,
    PRIVATE_CURRENCY_ENDPOINT,
    can_fetch_currencies,
    make_exchange,
)

EXCHANGES = ["binance", "mexc", "gate", "bybit", "okx", "bitget", "kucoin", "htx"]


@pytest.mark.parametrize("exchange_id", EXCHANGES)
async def test_implicit_currency_method_exists(exchange_id: str) -> None:
    # Проверка без сети: защита от переименования неявных методов при обновлении ccxt.
    ex = make_exchange(exchange_id, {})
    try:
        assert ex.id == exchange_id
        assert callable(getattr(ex, CURRENCY_ENDPOINTS[exchange_id]))
        assert ex.options.get("defaultType") == "spot"
    finally:
        await ex.close()


def test_private_endpoints_need_credentials() -> None:
    assert PRIVATE_CURRENCY_ENDPOINT == {"binance", "mexc", "bybit", "okx"}
    assert not can_fetch_currencies("binance", {})
    assert can_fetch_currencies("binance", {"apiKey": "k", "secret": "s"})
    assert can_fetch_currencies("gate", {})

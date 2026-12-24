from __future__ import annotations

from typing import Any

from arbmon.ops.smoke import SmokeResult, format_smoke, smoke_exchange, smoke_exit_code


class _Ex:
    def __init__(self, exchange_id: str, fail_public: bool = False) -> None:
        self.id = exchange_id
        self._fail_public = fail_public

    async def load_markets(self) -> dict[str, Any]:
        if self._fail_public:
            raise PermissionError("451 restricted location")
        return {}

    async def public_spot_get_currencies(self, params: dict[str, Any]) -> list[Any]:
        return []

    async def close(self) -> None:
        return None


async def test_smoke_ok_for_public_exchange() -> None:
    res = await smoke_exchange("gate", {}, exchange_factory=lambda i, c: _Ex(i))
    assert res == SmokeResult("gate", True, "", True, "")


async def test_smoke_reports_geo_block_and_skips_private_without_keys() -> None:
    res = await smoke_exchange("binance", {}, exchange_factory=lambda i, c: _Ex(i, True))
    assert not res.public_ok
    assert "PermissionError" in res.public_error
    assert res.currencies_ok is None  # без ключей приватный endpoint пропускается


def test_format_and_exit_code() -> None:
    ok = SmokeResult("gate", True, "", True, "")
    bad = SmokeResult("binance", False, "PermissionError: 451", None, "")
    text = format_smoke([ok, bad])
    assert "gate" in text and "OK" in text and "FAIL" in text and "skipped" in text
    assert smoke_exit_code([ok]) == 0
    assert smoke_exit_code([ok, bad]) == 1

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from arbmon import cli
from arbmon.ops.keycheck import KeyCheck, check_key, format_key_check, key_warning
from tests.helpers import REPO


class KeyedExchange:
    """ccxt-подобная биржа: отвечает только на запрос прав ключа."""

    def __init__(self, exchange_id: str, response: Any = None, error: Exception | None = None) -> None:
        self.id = exchange_id
        self._response = response
        self._error = error
        self.calls = 0
        self.closed = False

    async def _reply(self, params: dict[str, Any] | None = None) -> Any:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._response

    sapi_get_account_apirestrictions = _reply
    private_get_account_config = _reply
    private_get_v5_user_query_api = _reply

    async def close(self) -> None:
        self.closed = True


BINANCE_READ_ONLY = {
    "ipRestrict": True, "createTime": 1698645219000, "enableReading": True,
    "enableWithdrawals": False, "enableInternalTransfer": False, "enableMargin": False,
    "enableFutures": False, "permitsUniversalTransfer": False, "enableVanillaOptions": False,
    "enableFixApiTrade": False, "enableFixReadOnly": True, "enableSpotAndMarginTrading": False,
    "enablePortfolioMarginTrading": False,
}


async def test_binance_read_only_and_ip_bound() -> None:
    check = await check_key(KeyedExchange("binance", BINANCE_READ_ONLY))
    assert (check.verdict, check.ip_bound) == ("read_only", True)


async def test_binance_any_enable_or_permits_flag_is_dangerous() -> None:
    raw = BINANCE_READ_ONLY | {"ipRestrict": False, "enableWithdrawals": True,
                               "permitsUniversalTransfer": True}
    check = await check_key(KeyedExchange("binance", raw))
    assert (check.verdict, check.ip_bound) == ("dangerous", False)
    assert "enableWithdrawals" in check.detail and "permitsUniversalTransfer" in check.detail
    assert "enableReading" not in check.detail


@pytest.mark.parametrize("perm, ip, verdict, ip_bound", [
    ("read_only", "203.0.113.7", "read_only", True),
    ("read_only,trade,withdraw", "", "dangerous", False),
    ("read_only,trade", "203.0.113.7", "dangerous", True),
])
async def test_okx_perm_set(perm: str, ip: str, verdict: str, ip_bound: bool) -> None:
    raw = {"code": "0", "msg": "", "data": [{"perm": perm, "ip": ip, "uid": "1"}]}
    check = await check_key(KeyedExchange("okx", raw))
    assert (check.verdict, check.ip_bound) == (verdict, ip_bound)


@pytest.mark.parametrize("read_only, ips, verdict, ip_bound", [
    (1, ["203.0.113.7"], "read_only", True),
    (0, ["*"], "dangerous", False),
    (1, [], "read_only", False),
])
async def test_bybit_read_only_flag(read_only: int, ips: list[str], verdict: str,
                                    ip_bound: bool) -> None:
    raw = {"retCode": 0, "retMsg": "", "result": {"readOnly": read_only, "ips": ips, "secret": ""}}
    check = await check_key(KeyedExchange("bybit", raw))
    assert (check.verdict, check.ip_bound) == (verdict, ip_bound)


async def test_exchange_without_a_probe_is_checked_by_hand() -> None:
    ex = KeyedExchange("mexc", {"anything": True})
    check = await check_key(ex)
    assert check == KeyCheck("mexc", "unknown", None, "проверь права ключа вручную")
    assert ex.calls == 0


async def test_errors_and_unexpected_shapes_are_unknown_and_redacted() -> None:
    error = RuntimeError("okx GET https://www.okx.com/api/v5/account/config?sign=deadbeef 401")
    failed = await check_key(KeyedExchange("okx", error=error))
    assert failed.verdict == "unknown" and "deadbeef" not in failed.detail
    assert "RuntimeError" in failed.detail
    for ex in (KeyedExchange("okx", {"code": "0", "data": []}),
               KeyedExchange("bybit", {"retCode": 0, "result": {}}),
               KeyedExchange("binance", ["not", "a", "dict"])):
        check = await check_key(ex)
        assert check.verdict == "unknown" and check.detail  # короткое описание формы ответа


def test_lines_and_startup_warning() -> None:
    ok = KeyCheck("binance", "read_only", True, "apiRestrictions")
    loose = KeyCheck("okx", "read_only", False, "perm=read_only")
    manual = KeyCheck("mexc", "unknown", None, "проверь права ключа вручную")
    assert format_key_check(ok).startswith("binance: ✅ только чтение")
    assert "IP не привязан" in format_key_check(loose)
    assert key_warning([ok]) is None
    warning = key_warning([ok, loose, manual])
    assert warning is not None and "okx" in warning and "mexc" in warning
    assert "binance" not in warning


def test_key_check_command_prints_one_line_per_keyed_exchange(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    exchanges = {
        "binance": KeyedExchange("binance", BINANCE_READ_ONLY | {"enableWithdrawals": True}),
        "okx": KeyedExchange("okx", {"code": "0", "data": [{"perm": "read_only", "ip": "1.2.3.4"}]}),
        "mexc": KeyedExchange("mexc"),
    }

    class KeyedSecrets:
        def exchange_credentials(self, exchange_id: str) -> dict[str, str]:
            # фиктивные значения: реальные ключи тестам не нужны
            return {"apiKey": "k", "secret": "s"} if exchange_id in exchanges else {}

    monkeypatch.setattr(cli, "Secrets", KeyedSecrets)
    monkeypatch.setattr(cli, "make_exchange", lambda exchange_id, creds: exchanges[exchange_id])
    code = cli.main(["key-check", "--config", str(Path(REPO) / "config" / "config.yaml")])
    lines = capsys.readouterr().out.strip().splitlines()
    assert code == 1  # binance может выводить средства
    assert [line.split(":")[0] for line in lines] == ["binance", "mexc", "okx"]
    assert all(ex.closed for ex in exchanges.values())

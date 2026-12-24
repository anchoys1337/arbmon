from __future__ import annotations

from decimal import Decimal

import structlog

from arbmon.sources.cex.parsers import parse_currencies, to_bool, to_decimal

C = "0xDAC17F958D2EE523A2206206994597C13D831EC7"


def one(rows, code):  # type: ignore[no-untyped-def]
    return next(r for r in rows if r.network_code == code)


def test_helpers() -> None:
    assert to_decimal("1.5") == Decimal("1.5") and to_decimal("") is None and to_decimal("x") is None
    assert to_bool("true") is True and to_bool("prohibited") is False and to_bool("0") is False
    assert to_bool(None) is None and to_bool("weird") is None


def test_binance() -> None:
    raw = [{"coin": "ONE", "depositAllEnable": True, "withdrawAllEnable": False, "networkList": [
        {"network": "ETH", "depositEnable": True, "withdrawEnable": True, "withdrawFee": "120",
         "withdrawMin": "240", "withdrawMax": "9999999", "minConfirm": 12, "busy": True,
         "contractAddress": C}]}]
    r = one(parse_currencies("binance", raw), "ETH")
    assert (r.currency_id, r.deposit, r.withdraw, r.coin_withdraw) == ("ONE", True, True, False)
    assert r.deposit_degraded and r.withdraw_degraded
    assert r.withdraw_fee_fixed == Decimal(120) and r.confirmations == 12 and r.contract == C


def test_mexc() -> None:
    raw = [{"coin": "ONE", "networkList": [
        {"netWork": "ERC20", "network": "Ethereum(ERC20)", "depositEnable": False,
         "withdrawEnable": True, "withdrawFee": "10", "withdrawMin": "20", "withdrawMax": "100000",
         "minConfirm": 64, "contract": C}]}]
    r = one(parse_currencies("mexc", raw), "ERC20")
    assert (r.deposit, r.withdraw, r.withdraw_fee_fixed, r.contract) == (False, True, Decimal(10), C)


def test_bybit_unlimited_max_and_missing_fee() -> None:
    raw = {"retCode": 0, "result": {"rows": [{"coin": "ONE", "chains": [
        {"chain": "ETH", "chainDeposit": "1", "chainWithdraw": "1", "withdrawFee": "",
         "withdrawPercentageFee": "0.022", "withdrawMin": "5", "withdrawMax": "-1",
         "depositMin": "0", "confirmation": "6", "contractAddress": ""}]}]}}
    r = one(parse_currencies("bybit", raw), "ETH")
    assert r.withdraw is False  # пустая withdrawFee = вывод не поддерживается (документы Bybit)
    assert r.withdraw_fee_pct == Decimal("0.022") and r.withdraw_max is None and r.contract is None


def test_okx_strips_currency_prefix() -> None:
    raw = {"code": "0", "data": [
        {"ccy": "USDT", "chain": "USDT-Arbitrum One", "ctAddr": C, "canDep": True, "canWd": False,
         "fee": "0.1", "burningFeeRate": "", "minWd": "1", "maxWd": "1000000", "minDep": "0.1",
         "minDepArrivalConfirm": "64"}]}
    r = one(parse_currencies("okx", raw), "Arbitrum One")
    assert (r.deposit, r.withdraw, r.withdraw_fee_pct, r.confirmations) == (True, False, Decimal(0), 64)


def test_gate_delayed_and_delisted() -> None:
    raw = [{"currency": "ONE", "delisted": False, "chains": [
        {"name": "ETH", "addr": C, "deposit_disabled": False, "withdraw_disabled": False,
         "withdraw_delayed": True}]},
           {"currency": "OLD", "delisted": True, "chains": [
        {"name": "ETH", "addr": C, "deposit_disabled": False, "withdraw_disabled": False,
         "withdraw_delayed": False}]}]
    rows = parse_currencies("gate", raw)
    one_row = next(r for r in rows if r.currency_id == "ONE")
    old_row = next(r for r in rows if r.currency_id == "OLD")
    assert one_row.deposit is True and one_row.withdraw_degraded is True
    assert old_row.coin_deposit is False and old_row.coin_withdraw is False


def test_bitget_string_flags_and_congestion() -> None:
    raw = {"code": "00000", "data": [{"coin": "ONE", "chains": [
        {"chain": "ERC20", "rechargeable": "true", "withdrawable": "false", "withdrawFee": "2",
         "extraWithdrawFee": "0", "depositConfirm": "12", "minDepositAmount": "0.5",
         "minWithdrawAmount": "10", "contractAddress": C, "congestion": "congested"}]}]}
    r = one(parse_currencies("bitget", raw), "ERC20")
    assert (r.deposit, r.withdraw, r.deposit_degraded, r.deposit_min) == (True, False, True, Decimal("0.5"))


def test_kucoin() -> None:
    raw = {"code": "200000", "data": [{"currency": "ONE", "chains": [
        {"chainId": "eth", "chainName": "ERC20", "isDepositEnabled": True,
         "isWithdrawEnabled": True, "withdrawalMinFee": "3", "withdrawFeeRate": "0.001",
         "withdrawalMinSize": "10", "maxWithdraw": None, "depositMinSize": None, "confirms": 64,
         "contractAddress": C}]}]}
    r = one(parse_currencies("kucoin", raw), "eth")
    assert r.withdraw_fee_fixed == Decimal(3) and r.withdraw_fee_pct == Decimal("0.001")


def test_htx_base_chain_and_duplicate_fallback() -> None:
    raw = {"code": 200, "data": [{"currency": "one", "instStatus": "normal", "chains": [
        {"chain": "oneerc20", "baseChain": "ETH", "contractAddress": C, "depositStatus": "allowed",
         "withdrawStatus": "prohibited", "withdrawFeeType": "fixed", "transactFeeWithdraw": "5",
         "minWithdrawAmt": "10", "maxWithdrawAmt": "1000", "minDepositAmt": "1",
         "numOfConfirmations": 64},
        {"chain": "onebep20", "baseChain": "BSC", "contractAddress": C, "depositStatus": "allowed",
         "withdrawStatus": "allowed", "withdrawFeeType": "ratio", "transactFeeRateWithdraw": "0.002",
         "minTransactFeeWithdraw": "1", "numOfConfirmations": 15},
        {"chain": "oneerc20old", "baseChain": "ETH", "contractAddress": C,
         "depositStatus": "prohibited", "withdrawStatus": "prohibited"}]}]}
    rows = parse_currencies("htx", raw)
    codes = {r.network_code for r in rows}
    assert codes == {"oneerc20", "BSC", "oneerc20old"}  # ETH неоднозначен -> raw chain ids
    bsc = one(rows, "BSC")
    assert bsc.withdraw_fee_pct == Decimal("0.002") and bsc.withdraw_fee_fixed == Decimal(1)
    assert one(rows, "oneerc20").withdraw is False


def test_malformed_coin_is_skipped() -> None:
    raw = [{"coin": "OK", "networkList": [{"network": "ETH", "depositEnable": True,
                                           "withdrawEnable": True}]},
           {"broken": True}]
    rows = parse_currencies("binance", raw)
    assert [r.currency_id for r in rows] == ["OK"]


def test_okx_explicit_zero_fee_not_replaced() -> None:
    raw = {"code": "0", "data": [
        {"ccy": "ZERO", "chain": "ZERO-ETH", "ctAddr": C, "canDep": True, "canWd": True,
         "fee": "0", "minFee": "5", "burningFeeRate": "", "minWd": "1", "maxWd": "1000000",
         "minDep": "0.1", "minDepArrivalConfirm": "64"}]}
    r = one(parse_currencies("okx", raw), "ETH")
    assert r.withdraw_fee_fixed == Decimal(0), "explicit zero fee must not be replaced by minFee"


def test_kucoin_explicit_zero_fee_not_replaced() -> None:
    raw = {"code": "200000", "data": [{"currency": "ZERO", "chains": [
        {"chainId": "eth", "chainName": "ERC20", "isDepositEnabled": True,
         "isWithdrawEnabled": True, "withdrawalMinFee": "0", "withdrawMinFee": "5",
         "withdrawFeeRate": "0", "withdrawalMinSize": "10", "maxWithdraw": None,
         "depositMinSize": None, "confirms": 64, "contractAddress": C}]}]}
    r = one(parse_currencies("kucoin", raw), "eth")
    assert r.withdraw_fee_fixed == Decimal(0), "explicit zero fee must not be replaced by fallback"


def test_htx_circulated_explicit_zero_fee_not_replaced() -> None:
    raw = {"code": 200, "data": [{"currency": "zero", "instStatus": "normal", "chains": [
        {"chain": "zeroerc20", "baseChain": "ETH", "contractAddress": C, "depositStatus": "allowed",
         "withdrawStatus": "allowed", "withdrawFeeType": "circulated",
         "maxTransactFeeWithdraw": "0", "transactFeeWithdraw": "5",
         "minWithdrawAmt": "10", "maxWithdrawAmt": "1000", "minDepositAmt": "1",
         "numOfConfirmations": 64}]}]}
    r = one(parse_currencies("htx", raw), "ETH")
    assert r.withdraw_fee_fixed == Decimal(0), "explicit zero fee must not be replaced by fallback"


def test_parse_all_coins_failed() -> None:
    raw = [None, None]
    with structlog.testing.capture_logs() as cap_logs:
        rows = parse_currencies("binance", raw)
    assert rows == []
    assert len(cap_logs) == 1
    assert cap_logs[0]["event"] == "currency_parse_failed_all"
    assert cap_logs[0]["log_level"] == "error"
    assert cap_logs[0]["count"] == 2
    assert cap_logs[0]["total"] == 2
    assert not any(entry["event"] == "currency_entries_skipped" for entry in cap_logs)


def test_parse_one_good_coin_one_bad() -> None:
    raw = [{"coin": "OK", "networkList": [{"network": "ETH", "depositEnable": True,
                                           "withdrawEnable": True}]},
           None]
    with structlog.testing.capture_logs() as cap_logs:
        rows = parse_currencies("binance", raw)
    assert len(rows) == 1
    assert rows[0].currency_id == "OK"
    assert len(cap_logs) == 1
    assert cap_logs[0]["event"] == "currency_entries_skipped"
    assert cap_logs[0]["log_level"] == "warning"
    assert cap_logs[0]["count"] == 1
    assert not any(entry["event"] == "currency_parse_failed_all" for entry in cap_logs)


def test_binance_coin_with_bad_network_is_skipped_atomically() -> None:
    raw = [{"coin": "OK", "networkList": [
        {"network": "ETH", "depositEnable": True, "withdrawEnable": True, "withdrawFee": "1"}
    ]},
    {"coin": "PARTIAL", "networkList": [
        {"network": "BTC", "depositEnable": True, "withdrawEnable": True, "withdrawFee": "2"},
        None  # None роняет парсер (AttributeError)
    ]}]
    rows = parse_currencies("binance", raw)
    assert len(rows) == 1
    assert rows[0].currency_id == "OK"
    assert not any(r.currency_id == "PARTIAL" for r in rows), "coin with partial error must not leak any rows"


def test_parse_silent_empty_is_reported() -> None:
    raw = [{}, {}]
    with structlog.testing.capture_logs() as cap_logs:
        rows = parse_currencies("binance", raw)
    assert rows == []
    assert len(cap_logs) == 1
    assert cap_logs[0]["event"] == "currency_parse_failed_all"
    assert cap_logs[0]["log_level"] == "error"
    assert cap_logs[0]["count"] == 0
    assert cap_logs[0]["total"] == 2


def test_huge_integer_fields_are_dropped_not_expanded() -> None:
    from arbmon.sources.cex.parsers import _to_int

    assert _to_int("1e10") is None  # за пределом 10**9 — не число подтверждений
    assert _to_int("12") == 12 and _to_int(str(10**9)) == 10**9 and _to_int("-3") == -3
    # конечное Decimal, но int() строил бы число из миллиарда цифр и повесил бы цикл
    assert _to_int("1e999999999") is None and _to_int("-1e999999999") is None
    raw = [{"coin": "ONE", "networkList": [{"network": "ETH", "depositEnable": True,
                                            "withdrawEnable": True, "minConfirm": "1e999999999"}]}]
    assert parse_currencies("binance", raw)[0].confirmations is None

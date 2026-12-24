from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog

from arbmon.core.models import RawNetworkRow

_TRUE = {"true", "1", "allowed", "yes"}
_FALSE = {"false", "0", "prohibited", "suspend", "suspended", "no"}


def to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _first_decimal(*values: Any) -> Decimal | None:
    # "0" — законная бесплатная комиссия, а не отсутствие значения: `or` подменил бы её значением другого поля
    for value in values:
        number = to_decimal(value)
        if number is not None:
            return number
    return None


def to_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return None


_INT_LIMIT = 10**9


def _to_int(value: Any) -> int | None:
    number = to_decimal(value)
    # "1e999999999" — конечное Decimal, но int() строил бы из него число в миллиард цифр и повесил бы
    # опрос; сравнение не округляет по контексту Decimal, в отличие от abs()
    if number is None or not -_INT_LIMIT <= number <= _INT_LIMIT:
        return None
    return int(number)


def _limit(value: Any) -> Decimal | None:
    number = to_decimal(value)
    return None if number is None or number < 0 else number  # Bybit использует -1 для "no limit"


def _contract(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _binance(raw: Any) -> Iterable[RawNetworkRow]:
    for coin in raw:
        coin_dep = to_bool(coin.get("depositAllEnable"))
        coin_wd = to_bool(coin.get("withdrawAllEnable"))
        for n in coin.get("networkList") or []:
            busy = to_bool(n.get("busy")) is True
            yield RawNetworkRow(
                exchange="binance", currency_id=str(coin["coin"]), network_code=str(n["network"]),
                contract=_contract(n.get("contractAddress")),
                deposit=to_bool(n.get("depositEnable")), withdraw=to_bool(n.get("withdrawEnable")),
                coin_deposit=coin_dep, coin_withdraw=coin_wd,
                deposit_degraded=busy, withdraw_degraded=busy,
                withdraw_fee_fixed=to_decimal(n.get("withdrawFee")),
                withdraw_min=to_decimal(n.get("withdrawMin")), withdraw_max=_limit(n.get("withdrawMax")),
                confirmations=_to_int(n.get("minConfirm")),
                raw_status=f"dep={n.get('depositEnable')} wd={n.get('withdrawEnable')} busy={busy}",
            )


def _mexc(raw: Any) -> Iterable[RawNetworkRow]:
    for coin in raw:
        for n in coin.get("networkList") or []:
            yield RawNetworkRow(
                exchange="mexc", currency_id=str(coin["coin"]),
                network_code=str(n.get("netWork") or n["network"]),
                contract=_contract(n.get("contract")),
                deposit=to_bool(n.get("depositEnable")), withdraw=to_bool(n.get("withdrawEnable")),
                withdraw_fee_fixed=to_decimal(n.get("withdrawFee")),
                withdraw_min=to_decimal(n.get("withdrawMin")), withdraw_max=_limit(n.get("withdrawMax")),
                confirmations=_to_int(n.get("minConfirm")),
                raw_status=f"dep={n.get('depositEnable')} wd={n.get('withdrawEnable')}",
            )


def _bybit(raw: Any) -> Iterable[RawNetworkRow]:
    for coin in raw["result"]["rows"]:
        for ch in coin.get("chains") or []:
            fee_raw = ch.get("withdrawFee")
            withdraw = to_bool(ch.get("chainWithdraw"))
            if fee_raw is not None and str(fee_raw).strip() == "":
                withdraw = False  # пустая withdrawFee = вывод не поддерживается (документы Bybit)
            yield RawNetworkRow(
                exchange="bybit", currency_id=str(coin["coin"]), network_code=str(ch["chain"]),
                contract=_contract(ch.get("contractAddress")),
                deposit=to_bool(ch.get("chainDeposit")), withdraw=withdraw,
                withdraw_fee_fixed=to_decimal(fee_raw),
                withdraw_fee_pct=to_decimal(ch.get("withdrawPercentageFee")) or Decimal(0),
                withdraw_min=to_decimal(ch.get("withdrawMin")), withdraw_max=_limit(ch.get("withdrawMax")),
                deposit_min=to_decimal(ch.get("depositMin")),
                confirmations=_to_int(ch.get("confirmation")),
                raw_status=f"dep={ch.get('chainDeposit')} wd={ch.get('chainWithdraw')}",
            )


def _okx(raw: Any) -> Iterable[RawNetworkRow]:
    for d in raw["data"]:
        ccy, chain = str(d["ccy"]), str(d["chain"])
        code = chain[len(ccy) + 1 :] if chain.startswith(f"{ccy}-") else chain
        yield RawNetworkRow(
            exchange="okx", currency_id=ccy, network_code=code,
            contract=_contract(d.get("ctAddr")),
            deposit=to_bool(d.get("canDep")), withdraw=to_bool(d.get("canWd")),
            withdraw_fee_fixed=_first_decimal(d.get("fee"), d.get("minFee")),
            withdraw_fee_pct=to_decimal(d.get("burningFeeRate")) or Decimal(0),
            withdraw_min=to_decimal(d.get("minWd")), withdraw_max=_limit(d.get("maxWd")),
            deposit_min=to_decimal(d.get("minDep")),
            confirmations=_to_int(d.get("minDepArrivalConfirm")),
            raw_status=f"dep={d.get('canDep')} wd={d.get('canWd')}",
        )


def _gate(raw: Any) -> Iterable[RawNetworkRow]:
    for c in raw:
        # Флаги на уровне валюты описывают только цепь по умолчанию; только "delisted" применяется ко всем.
        delisted = to_bool(c.get("delisted")) is True
        coin_flag = False if delisted else None
        for ch in c.get("chains") or []:
            dep_disabled = to_bool(ch.get("deposit_disabled"))
            wd_disabled = to_bool(ch.get("withdraw_disabled"))
            yield RawNetworkRow(
                exchange="gate", currency_id=str(c["currency"]), network_code=str(ch["name"]),
                contract=_contract(ch.get("addr")),
                deposit=None if dep_disabled is None else not dep_disabled,
                withdraw=None if wd_disabled is None else not wd_disabled,
                coin_deposit=coin_flag, coin_withdraw=coin_flag,
                withdraw_degraded=to_bool(ch.get("withdraw_delayed")) is True,
                raw_status=f"dep_off={dep_disabled} wd_off={wd_disabled} delayed={ch.get('withdraw_delayed')}",
            )


def _bitget(raw: Any) -> Iterable[RawNetworkRow]:
    for coin in raw["data"]:
        for ch in coin.get("chains") or []:
            congested = str(ch.get("congestion") or "normal").lower() != "normal"
            # у Bitget withdrawable бывает "false" на всех строках: достоверность флага оценивает WalletStatusTracker (FLAG_UNRELIABLE -> UNKNOWN), парсер отдаёт значение как есть
            yield RawNetworkRow(
                exchange="bitget", currency_id=str(coin["coin"]), network_code=str(ch["chain"]),
                contract=_contract(ch.get("contractAddress")),
                deposit=to_bool(ch.get("rechargeable")), withdraw=to_bool(ch.get("withdrawable")),
                deposit_degraded=congested, withdraw_degraded=congested,
                withdraw_fee_fixed=to_decimal(ch.get("withdrawFee")),
                # extraWithdrawFee — это процент по документам Bitget; реальные снимки показывают "0" — перепроверить при изменении.
                withdraw_fee_pct=to_decimal(ch.get("extraWithdrawFee")) or Decimal(0),
                withdraw_min=to_decimal(ch.get("minWithdrawAmount")),
                deposit_min=to_decimal(ch.get("minDepositAmount")),
                confirmations=_to_int(ch.get("depositConfirm")),
                raw_status=f"dep={ch.get('rechargeable')} wd={ch.get('withdrawable')}",
            )


def _kucoin(raw: Any) -> Iterable[RawNetworkRow]:
    data = raw["data"]
    for c in data if isinstance(data, list) else [data]:
        for ch in c.get("chains") or []:
            yield RawNetworkRow(
                exchange="kucoin", currency_id=str(c["currency"]),
                network_code=str(ch.get("chainId") or ch["chainName"]),
                contract=_contract(ch.get("contractAddress")),
                deposit=to_bool(ch.get("isDepositEnabled")), withdraw=to_bool(ch.get("isWithdrawEnabled")),
                withdraw_fee_fixed=_first_decimal(ch.get("withdrawalMinFee"),
                ch.get("withdrawMinFee")),
                withdraw_fee_pct=to_decimal(ch.get("withdrawFeeRate")) or Decimal(0),
                withdraw_min=to_decimal(ch.get("withdrawalMinSize")),
                withdraw_max=_limit(ch.get("maxWithdraw")),
                deposit_min=to_decimal(ch.get("depositMinSize")),
                confirmations=_to_int(ch.get("confirms")),
                raw_status=f"dep={ch.get('isDepositEnabled')} wd={ch.get('isWithdrawEnabled')}",
            )


def _htx_fees(ch: dict[str, Any]) -> tuple[Decimal | None, Decimal]:
    fee_type = ch.get("withdrawFeeType")
    if fee_type == "ratio":
        return to_decimal(ch.get("minTransactFeeWithdraw")), (
            to_decimal(ch.get("transactFeeRateWithdraw")) or Decimal(0)
        )
    if fee_type == "circulated":  # плавающий сбор: берем верх диапазона, чтобы быть консервативнее
        return _first_decimal(ch.get("maxTransactFeeWithdraw"),
            ch.get("transactFeeWithdraw")), Decimal(0)
    return to_decimal(ch.get("transactFeeWithdraw")), Decimal(0)


def _htx(raw: Any) -> Iterable[RawNetworkRow]:
    for c in raw["data"]:
        chains = c.get("chains") or []
        base_counts = Counter(ch.get("baseChain") for ch in chains if ch.get("baseChain"))
        delisted = str(c.get("instStatus") or "normal").lower() == "delisted"
        coin_flag = False if delisted else None
        for ch in chains:
            base = ch.get("baseChain")
            code = base if base and base_counts[base] == 1 else ch["chain"]
            fixed, pct = _htx_fees(ch)
            yield RawNetworkRow(
                exchange="htx", currency_id=str(c["currency"]), network_code=str(code),
                contract=_contract(ch.get("contractAddress")),
                deposit=to_bool(ch.get("depositStatus")), withdraw=to_bool(ch.get("withdrawStatus")),
                coin_deposit=coin_flag, coin_withdraw=coin_flag,
                withdraw_fee_fixed=fixed, withdraw_fee_pct=pct,
                withdraw_min=to_decimal(ch.get("minWithdrawAmt")),
                withdraw_max=_limit(ch.get("maxWithdrawAmt")),
                deposit_min=to_decimal(ch.get("minDepositAmt")),
                confirmations=_to_int(ch.get("numOfConfirmations")),
                raw_status=f"dep={ch.get('depositStatus')} wd={ch.get('withdrawStatus')}",
            )


PARSERS: dict[str, Callable[[Any], Iterable[RawNetworkRow]]] = {
    "binance": _binance, "mexc": _mexc, "bybit": _bybit, "okx": _okx,
    "gate": _gate, "bitget": _bitget, "kucoin": _kucoin, "htx": _htx,
}


def parse_currencies(exchange_id: str, raw: Any) -> list[RawNetworkRow]:
    return parse_currencies_checked(exchange_id, raw)[0]


def parse_currencies_checked(exchange_id: str, raw: Any) -> tuple[list[RawNetworkRow], bool]:
    """Строки снимка и признак "непустой ответ не дал ни одной строки" (сломан маппинг парсера)."""
    parser = PARSERS[exchange_id]
    rows: list[RawNetworkRow] = []
    skipped = 0
    chunks = list(_split(exchange_id, raw))
    # Парсим монету за монетой, чтобы одна неправильная запись не привела к потере всего снимка.
    for chunk in chunks:
        try:
            coin_rows = list(parser(chunk))
            rows.extend(coin_rows)
        except (KeyError, TypeError, AttributeError, ValueError):
            skipped += 1
    if chunks and not rows:
        # непустой ответ без единой строки — сломан маппинг (биржа переименовала поле или запись падает целиком): отличаем от одной битой записи; пустой снимок трекер покажет как MASS_FLIP, а причину видно только здесь
        structlog.get_logger().error("currency_parse_failed_all", exchange=exchange_id, count=skipped, total=len(chunks))
    elif skipped:
        structlog.get_logger().warning("currency_entries_skipped", exchange=exchange_id, count=skipped)
    return rows, bool(chunks) and not rows


def _split(exchange_id: str, raw: Any) -> Iterable[Any]:
    if exchange_id in ("binance", "mexc", "gate"):
        return ([coin] for coin in raw)
    if exchange_id == "bybit":
        return ({"result": {"rows": [coin]}} for coin in raw["result"]["rows"])
    data = raw["data"]
    if not isinstance(data, list):
        data = [data]
    return ({"data": [entry]} for entry in data)

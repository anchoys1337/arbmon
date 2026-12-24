from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from html import escape
from typing import Any, Literal

from arbmon.logs import redact_error

Verdict = Literal["read_only", "dangerous", "unknown"]

# Binance: права, которые безопасны для монитора (чтение); любой другой enable*/permits* — это
# торговля, вывод или переводы, т.е. ключ перестаёт быть "только для чтения"
_BINANCE_READ = frozenset({"enableReading", "enableFixReadOnly"})
_MANUAL = "проверь права ключа вручную"


@dataclass(frozen=True, slots=True)
class KeyCheck:
    exchange: str
    verdict: Verdict
    ip_bound: bool | None
    detail: str


def _unknown(exchange: str, detail: str) -> KeyCheck:
    return KeyCheck(exchange, "unknown", None, detail)


async def _binance(ex: Any) -> KeyCheck:
    raw = await ex.sapi_get_account_apirestrictions()
    if not isinstance(raw, dict):
        return _unknown(ex.id, "неожиданный ответ apiRestrictions")
    flags = {k: v for k, v in raw.items()
             if isinstance(v, bool) and k.startswith(("enable", "permits"))}
    if not flags:
        return _unknown(ex.id, "в ответе apiRestrictions нет флагов прав")
    ip = raw.get("ipRestrict")
    ip_bound = ip if isinstance(ip, bool) else None
    granted = sorted(k for k, v in flags.items() if v and k not in _BINANCE_READ)
    if granted:
        return KeyCheck(ex.id, "dangerous", ip_bound, "включены права: " + ", ".join(granted))
    return KeyCheck(ex.id, "read_only", ip_bound, "apiRestrictions")


async def _okx(ex: Any) -> KeyCheck:
    raw = await ex.private_get_account_config()
    data = raw.get("data") if isinstance(raw, dict) else None
    first = data[0] if isinstance(data, list) and data else None
    if not isinstance(first, dict) or not isinstance(first.get("perm"), str):
        return _unknown(ex.id, "неожиданный ответ account/config: нет perm")
    perms = {p.strip() for p in first["perm"].split(",") if p.strip()}
    ip_bound = bool(first.get("ip"))
    if perms == {"read_only"}:
        return KeyCheck(ex.id, "read_only", ip_bound, "perm=read_only")
    if not perms - {"read_only"}:
        return _unknown(ex.id, "пустой perm в account/config")
    return KeyCheck(ex.id, "dangerous", ip_bound, "права ключа: " + ", ".join(sorted(perms)))


async def _bybit(ex: Any) -> KeyCheck:
    raw = await ex.private_get_v5_user_query_api()
    result = raw.get("result") if isinstance(raw, dict) else None
    if not isinstance(result, dict) or "readOnly" not in result:
        return _unknown(ex.id, "неожиданный ответ query-api: нет readOnly")
    ips = result.get("ips")
    ip_bound = (bool(ips) and ips != ["*"]) if isinstance(ips, list) else None
    flag = str(result["readOnly"])
    if flag == "1":
        return KeyCheck(ex.id, "read_only", ip_bound, "readOnly=1")
    if flag == "0":
        return KeyCheck(ex.id, "dangerous", ip_bound, "readOnly=0: ключ с правом записи")
    return _unknown(ex.id, f"неожиданное значение readOnly={flag[:20]}")


_PROBES: dict[str, Callable[[Any], Awaitable[KeyCheck]]] = {
    "binance": _binance, "okx": _okx, "bybit": _bybit,
}


async def check_key(ex: Any) -> KeyCheck:
    """Права ключа по ответу самой биржи: монитор не торгует, но ключ в ccxt смог бы."""
    probe = _PROBES.get(ex.id)
    if probe is None:
        return _unknown(ex.id, _MANUAL)  # у MEXC нет публичного метода, который вернул бы права
    try:
        return await probe(ex)
    except Exception as exc:
        return _unknown(ex.id, redact_error(exc))


async def check_keys(exchanges: Mapping[str, Any]) -> list[KeyCheck]:
    return list(await asyncio.gather(*(check_key(ex) for ex in exchanges.values())))


_VERDICT = {
    "read_only": "✅ только чтение",
    "dangerous": "⛔ ключ не только для чтения",
    "unknown": "❓ права не проверены",
}
_IP = {True: "IP привязан", False: "IP не привязан", None: "привязка IP неизвестна"}


def format_key_check(check: KeyCheck) -> str:
    return f"{check.exchange}: {_VERDICT[check.verdict]} ({check.detail}) · {_IP[check.ip_bound]}"


def key_warning(checks: Iterable[KeyCheck]) -> str | None:
    """Одно предупреждение админу: права не проверены или ключ работает с любого IP."""
    items = []
    for c in checks:
        problems = []
        if c.verdict == "unknown":
            problems.append(f"права не проверены ({c.detail})")
        if c.ip_bound is not True:
            problems.append(_IP[c.ip_bound])
        if problems:
            items.append(f"{c.exchange}: {', '.join(problems)}")
    if not items:
        return None
    return "⚠️ ключи API: " + escape("; ".join(items)) + ". Работаю дальше."


def refusal_text(dangerous: Iterable[KeyCheck]) -> str:
    listed = "; ".join(f"{c.exchange}: {c.detail}" for c in dangerous)
    return (f"⛔ arbmon не запущен: ключ API не только для чтения — {escape(listed)}. "
            "Замени ключ на read-only и перезапусти сервис.")

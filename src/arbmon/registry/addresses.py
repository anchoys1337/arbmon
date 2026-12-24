from __future__ import annotations

import re

from arbmon.registry.chains import ANCHORS, CHAINS, EVM, SVM

_EVM_RE = re.compile(r"^0[xX][0-9a-fA-F]{40}$")
_BARE_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_ZERO_EVM = "0x" + "0" * 40


def normalize_contract(family: str, raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    if family == EVM:
        if _BARE_HEX_RE.match(value):
            value = "0x" + value
        if not _EVM_RE.match(value):
            return None
        lowered = value.lower()
        return None if lowered == _ZERO_EVM else lowered
    if family == SVM:
        # base58 учитывает регистр: приведение в нижний регистр указало бы на другой mint
        return value if _SOL_RE.match(value) else None
    return None


def family_of_chain(chain: str) -> str:
    return CHAINS[chain].family


_ANCHOR_INDEX: dict[str, str] = {
    normalized: chain
    for chain, _token, contract in ANCHORS
    if (normalized := normalize_contract(family_of_chain(chain), contract)) is not None
}


def anchor_chain(raw: str | None) -> str | None:
    for family in (EVM, SVM):
        normalized = normalize_contract(family, raw)
        if normalized is not None and normalized in _ANCHOR_INDEX:
            return _ANCHOR_INDEX[normalized]
    return None


def contracts_equal(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    # HTX v1 отдаёт EVM-адрес без 0x, регистр в EVM не значим; прочие строки (TON, TRON…) сравниваются как раньше
    ea, eb = normalize_contract(EVM, a), normalize_contract(EVM, b)
    if ea is not None and eb is not None:
        return ea == eb
    if a.startswith("0x") and b.startswith("0x"):
        return a.lower() == b.lower()
    return a == b

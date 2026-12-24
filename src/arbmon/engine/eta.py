from __future__ import annotations

from arbmon.config import ChainConfig

_FALLBACK_BLOCK_S = 12.0
_FALLBACK_CONFIRMATIONS = 12


def estimate_eta_s(
    withdraw_processing_min: float, confirmations: int | None, chain: ChainConfig | None
) -> float:
    block = chain.block_time_s if chain is not None else _FALLBACK_BLOCK_S
    if confirmations is None:
        confirmations = chain.default_confirmations if chain is not None else _FALLBACK_CONFIRMATIONS
    return max(0.0, withdraw_processing_min * 60 + confirmations * block)


def eta_bucket(eta_s: float) -> str:
    if eta_s < 300:
        return "FAST"
    return "MED" if eta_s < 1800 else "SLOW"

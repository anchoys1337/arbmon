from __future__ import annotations

from collections import Counter
from enum import StrEnum


class Gate(StrEnum):
    IDENTITY = "identity"
    TRANSFER = "transfer"
    FRESHNESS = "freshness"
    GROSS = "gross"
    LIQUIDITY = "liquidity"
    NET = "net"
    ANOMALY = "anomaly"
    CHRONIC = "chronic"
    DEDUP = "dedup"
    ERROR = "error"


class GateCounter:
    def __init__(self) -> None:
        self._counts: Counter[str] = Counter()

    def reject(self, gate: Gate) -> None:
        self._counts[gate.value] += 1

    def snapshot(self) -> dict[str, int]:
        return dict(self._counts)

    def snapshot_and_reset(self) -> dict[str, int]:
        out = dict(self._counts)
        self._counts.clear()
        return out

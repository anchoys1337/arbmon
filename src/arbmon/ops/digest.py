from __future__ import annotations

from collections.abc import Mapping


def _gates(title: str, gates: Mapping[str, int]) -> str:
    if not gates:
        return f"{title}: —"
    parts = ", ".join(f"{k}: {v}" for k, v in sorted(gates.items(), key=lambda kv: -kv[1]))
    return f"{title}: {parts}"


def build_digest(
    scan_gates: Mapping[str, int],
    verify_gates: Mapping[str, int],
    lifecycle_gates: Mapping[str, int],
    precision: tuple[int, int],
    source_ages: Mapping[str, float],  # "binance wallets" / "binance tickers" -> секунды
    stale_after_s: float = 120.0,  # thresholds.source_silent_alert_s
) -> str:
    ok, total = precision
    share = f"{ok * 100 // total}%" if total else "—"
    stale = [f"⚠️ {source}: нет данных {age:.0f} с"
             for source, age in sorted(source_ages.items()) if age > stale_after_s]
    return "\n".join([
        "📊 Дайджест",
        _gates("Отсев на скрининге (последний проход)", scan_gates),
        _gates("Отсев на верификации", verify_gates),
        _gates("Подавлено lifecycle", lifecycle_gates),
        f"Precision HIGH (T+ETA) за сутки: {share} ({ok}/{total})",  # spec §6.7: за сутки
        *stale,
    ])

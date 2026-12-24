from __future__ import annotations

from arbmon.ops.digest import build_digest


def test_digest_mentions_gates_precision_and_stale_sources() -> None:
    text = build_digest({"gross": 900, "transfer": 50}, {"net": 12}, {"dedup": 3}, (7, 10),
                        {"binance wallets": 20.0, "gate tickers": 400.0})
    assert "gross: 900" in text and "net: 12" in text and "dedup: 3" in text
    assert "70%" in text and "7/10" in text
    assert "⚠️ gate tickers: нет данных 400 с" in text and "binance" not in text

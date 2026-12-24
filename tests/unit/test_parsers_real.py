from __future__ import annotations

import json
from pathlib import Path

import pytest

from arbmon.registry.addresses import normalize_contract
from arbmon.registry.chains import EVM
from arbmon.sources.cex.parsers import parse_currencies

REAL = Path(__file__).resolve().parents[1] / "fixtures" / "cex" / "real"
USDT_ETH = "0xdac17f958d2ee523a2206206994597c13d831ec7"
EXCHANGES = ["binance", "mexc", "gate", "bybit", "okx", "bitget", "kucoin", "htx"]


@pytest.mark.parametrize("exchange_id", EXCHANGES)
def test_real_capture_parses(exchange_id: str) -> None:
    path = REAL / f"{exchange_id}_currencies.json"
    if not path.exists():
        pytest.skip(f"capture first: uv run arbmon record-once {exchange_id}")
    rows = parse_currencies(exchange_id, json.loads(path.read_text(encoding="utf-8")))
    assert len(rows) >= 50
    usdt = [r for r in rows if r.currency_id.casefold() == "usdt"]
    assert any(normalize_contract(EVM, r.contract) == USDT_ETH for r in usdt), (
        "USDT on Ethereum not found: the field mapping for this exchange changed"
    )
    for r in rows:
        assert r.deposit in (True, False, None) and r.withdraw in (True, False, None)

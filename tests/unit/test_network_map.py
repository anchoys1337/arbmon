from __future__ import annotations

import asyncio

import pytest

from arbmon.config import AppConfig, ExchangeConfig, Secrets
from arbmon.core.models import RawNetworkRow
from arbmon.ops.network_codes import load_rows, render_network_report
from arbmon.registry.network_map import NetworkAliasMap

USDT_ETH = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
USDT_BSC = "0x55d398326f99059fF775485246999027B3197955"
USDT_SOL = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
OTHER_EVM = "0x1217bfe6c773eec6cc4a38b5dc45b92292b6e189"


def row(ex: str, cur: str, code: str, contract: str | None) -> RawNetworkRow:
    return RawNetworkRow(exchange=ex, currency_id=cur, network_code=code, contract=contract,
                         deposit=True, withdraw=True)


def test_anchor_derivation_and_unknowns() -> None:
    rows = [
        row("mexc", "USDT", "ERC20", USDT_ETH),
        row("mexc", "USDT", "BEP20(BSC)", USDT_BSC),
        row("mexc", "USDT", "SOL", USDT_SOL),
        row("mexc", "ONE", "ERC20", OTHER_EVM),
        row("mexc", "FOO", "CELO", OTHER_EVM),    # EVM-похожий контракт без якоря -> unknown
        row("mexc", "BTC", "BTC", None),          # без контракта -> не попадает в отчёт
    ]
    amap = NetworkAliasMap.derive(rows, {})
    assert amap.chain_for("mexc", "ERC20") == "ethereum"
    assert amap.chain_for("mexc", "BEP20(BSC)") == "bsc"
    assert amap.chain_for("mexc", "SOL") == "solana"
    assert amap.chain_for("mexc", "CELO") is None
    assert amap.unknown_codes() == {"mexc": {"CELO"}}


def test_overrides_and_ignore() -> None:
    rows = [row("gate", "USDT", "ETH", USDT_ETH), row("gate", "FOO", "BASEEVM", OTHER_EVM),
            row("gate", "BAR", "CELO", OTHER_EVM)]
    amap = NetworkAliasMap.derive(rows, {"gate": {"BASEEVM": "base", "CELO": "ignore"}})
    assert amap.chain_for("gate", "BASEEVM") == "base"
    assert amap.chain_for("gate", "CELO") is None
    assert amap.unknown_codes() == {}


def test_conflicting_anchors_are_not_mapped() -> None:
    rows = [row("x", "USDT", "WEIRD", USDT_ETH), row("x", "USDC", "WEIRD", USDT_BSC)]
    amap = NetworkAliasMap.derive(rows, {})
    assert amap.chain_for("x", "WEIRD") is None
    assert amap.conflicts() == {("x", "WEIRD"): {"ethereum", "bsc"}}


def test_report_lists_sections() -> None:
    rows = [row("mexc", "USDT", "ERC20", USDT_ETH), row("mexc", "FOO", "CELO", OTHER_EVM)]
    text = render_network_report(NetworkAliasMap.derive(rows, {}))
    assert "mexc ERC20 -> ethereum" in text
    assert "UNKNOWN mexc CELO" in text


def test_override_unknown_chain_id() -> None:
    with pytest.raises(ValueError, match="bas"):
        NetworkAliasMap.derive([], {"mexc": {"X": "bas"}})


def test_single_anchor_weak_mapping() -> None:
    rows = [row("mexc", "USDT", "X", USDT_ETH)]
    amap = NetworkAliasMap.derive(rows, {})
    assert amap.weak_mappings() == {("mexc", "X")}


def test_multiple_anchors_not_weak() -> None:
    rows = [
        row("mexc", "USDT", "X", USDT_ETH),
        row("mexc", "USDC", "X", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"),
    ]
    amap = NetworkAliasMap.derive(rows, {})
    assert amap.weak_mappings() == set()


def test_override_removes_weak() -> None:
    rows = [row("mexc", "USDT", "X", USDT_ETH)]
    amap = NetworkAliasMap.derive(rows, {"mexc": {"X": "ethereum"}})
    assert amap.weak_mappings() == set()


def test_report_shows_weak_mappings() -> None:
    rows = [row("mexc", "USDT", "X", USDT_ETH)]
    text = render_network_report(NetworkAliasMap.derive(rows, {}))
    assert "mexc X -> ethereum  (1 anchor: verify)" in text


def test_load_rows_logs_skipped_exchanges(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import structlog

    config = AppConfig(
        exchanges=[ExchangeConfig(id="binance"), ExchangeConfig(id="mexc")],
        chains=[],
    )
    with structlog.testing.capture_logs() as cap_logs:
        rows = asyncio.run(load_rows(config, Secrets(_env_file=None), tmp_path))
    assert rows == []
    # два предупреждения — по одному на каждую биржу
    warnings = [log for log in cap_logs if log.get("log_level") == "warning"]
    assert len(warnings) == 2
    assert all(log.get("event") == "network_codes_exchange_skipped" for log in warnings)
    assert {log["exchange"] for log in warnings} == {"binance", "mexc"}
    assert all(log.get("reason") == "no capture file" for log in warnings)

from __future__ import annotations

from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from arbmon.registry.addresses import (
    anchor_chain,
    contracts_equal,
    family_of_chain,
    normalize_contract,
)
from arbmon.registry.chains import ANCHORS, CHAINS, EVM, SVM
from arbmon.registry.units import power_of_ten_mismatch, prefix_multiplier

USDT_ETH = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
USDC_SOL = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def test_evm_contract_is_lowercased_and_validated() -> None:
    assert normalize_contract(EVM, USDT_ETH) == USDT_ETH.lower()
    assert normalize_contract(EVM, USDT_ETH[2:]) == USDT_ETH.lower()  # стиль HTX v1 без 0x
    assert normalize_contract(EVM, "0X" + USDT_ETH[2:]) == USDT_ETH.lower()  # заглавная X тоже должна работать
    for junk in ["", "-", "0x", "0x" + "0" * 40, "aaaaa000000111111xxx00000xxx000111", None]:
        assert normalize_contract(EVM, junk) is None


def test_solana_contract_keeps_case() -> None:
    assert normalize_contract(SVM, USDC_SOL) == USDC_SOL
    assert normalize_contract(SVM, USDC_SOL.lower()) == USDC_SOL.lower()  # валидный base58, другой ключ
    assert normalize_contract(SVM, "0OIl" * 10) is None  # 0, O, I, l не являются base58


def test_anchor_chain_detects_stablecoins() -> None:
    assert anchor_chain(USDT_ETH) == "ethereum"
    assert anchor_chain("0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9") == "arbitrum"
    assert anchor_chain(USDC_SOL) == "solana"
    assert anchor_chain("0x1217bfe6c773eec6cc4a38b5dc45b92292b6e189") is None
    assert anchor_chain(None) is None


def test_every_anchor_chain_is_known_and_valid() -> None:
    for chain, _token, contract in ANCHORS:
        assert chain in CHAINS
        assert normalize_contract(family_of_chain(chain), contract) is not None


def test_contracts_equal() -> None:
    assert contracts_equal(USDT_ETH, USDT_ETH.lower())
    assert not contracts_equal(USDC_SOL, USDC_SOL.lower())
    assert not contracts_equal(None, None)
    assert contracts_equal(USDT_ETH, USDT_ETH[2:])  # с 0x и без 0x
    assert contracts_equal("0X" + USDT_ETH[2:], USDT_ETH)  # заглавная X и нижняя x
    assert contracts_equal("EQAbc-ton_1", "EQAbc-ton_1")  # неEVM адреса сравниваются как раньше


def test_prefix_multiplier() -> None:
    assert prefix_multiplier("1000SATS") == 1000
    assert prefix_multiplier("1MBABYDOGE") == 1_000_000
    assert prefix_multiplier("1000000MOG") == 1_000_000
    assert prefix_multiplier("1INCH") == 1
    assert prefix_multiplier("ONE") == 1


def test_power_of_ten_mismatch_examples() -> None:
    assert power_of_ten_mismatch(Decimal(1000)) == 3
    assert power_of_ten_mismatch(Decimal("0.001")) == -3
    assert power_of_ten_mismatch(Decimal(950)) == 3
    assert power_of_ten_mismatch(Decimal(700)) is None
    assert power_of_ten_mismatch(Decimal("1.5")) is None  # реальный спред
    assert power_of_ten_mismatch(Decimal(12)) is None  # |k| = 1 ниже min_power
    assert power_of_ten_mismatch(Decimal("1E309")) == 309  # вне диапазона float
    assert power_of_ten_mismatch(Decimal("1E-400")) == -400  # вне диапазона float
    assert power_of_ten_mismatch(Decimal("NaN")) is None  # не число
    assert power_of_ten_mismatch(Decimal("Infinity")) is None  # бесконечность
    assert power_of_ten_mismatch(Decimal(1150)) == 3  # верхняя граница ±15%
    assert power_of_ten_mismatch(Decimal(850)) == 3  # нижняя граница ±15%
    assert power_of_ten_mismatch(Decimal("1150.0001")) is None  # за границей ±15%


@given(k=st.integers(min_value=2, max_value=6), factor=st.decimals("0.9", "1.1", places=3),
       negative=st.booleans())
def test_power_of_ten_mismatch_property(k: int, factor: Decimal, negative: bool) -> None:
    power = -k if negative else k
    assert power_of_ten_mismatch(Decimal(10) ** power * factor) == power

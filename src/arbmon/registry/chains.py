from __future__ import annotations

from dataclasses import dataclass

EVM = "evm"
SVM = "svm"


@dataclass(frozen=True, slots=True)
class ChainInfo:
    id: str
    family: str
    name: str
    explorer_token_url: str  # шаблон для str.format(address=...)


CHAINS: dict[str, ChainInfo] = {
    c.id: c
    for c in (
        ChainInfo("ethereum", EVM, "Ethereum", "https://etherscan.io/token/{address}"),
        ChainInfo("bsc", EVM, "BNB Chain", "https://bscscan.com/token/{address}"),
        ChainInfo("arbitrum", EVM, "Arbitrum One", "https://arbiscan.io/token/{address}"),
        ChainInfo("base", EVM, "Base", "https://basescan.org/token/{address}"),
        ChainInfo("polygon", EVM, "Polygon", "https://polygonscan.com/token/{address}"),
        ChainInfo("optimism", EVM, "Optimism", "https://optimistic.etherscan.io/token/{address}"),
        ChainInfo("avalanche", EVM, "Avalanche C-Chain", "https://snowtrace.io/token/{address}"),
        ChainInfo("solana", SVM, "Solana", "https://solscan.io/token/{address}"),
    )
}

# Канонические контракты стейблкойнов. Используются только для определения сетей по кодам обменов
# (если обмен выставляет USDT под кодом X с контрактом Ethereum USDT, то X = ethereum).
# Никогда не используются как идентификатор токена для арбитража.
ANCHORS: tuple[tuple[str, str, str], ...] = (
    ("ethereum", "USDT", "0xdac17f958d2ee523a2206206994597c13d831ec7"),
    ("ethereum", "USDC", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"),
    ("bsc", "USDT", "0x55d398326f99059ff775485246999027b3197955"),
    ("bsc", "USDC", "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"),
    ("arbitrum", "USDT", "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9"),
    ("arbitrum", "USDC", "0xaf88d065e77c8cc2239327c5edb3a432268e5831"),
    ("arbitrum", "USDC.e", "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8"),
    ("base", "USDC", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"),
    ("polygon", "USDT", "0xc2132d05d31c914a87c6611c10748aeb04b58e8f"),
    ("polygon", "USDC", "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359"),
    ("polygon", "USDC.e", "0x2791bca1f2de4661ed88a30c99a7a9449aa84174"),
    ("optimism", "USDT", "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58"),
    ("optimism", "USDC", "0x0b2c639c533813f4aa9d7837caf62653d097ff85"),
    ("avalanche", "USDT", "0x9702230a8ea53601f5cd2dc00fdbc13d4df4a8c7"),
    ("avalanche", "USDC", "0xb97ef9ef8734c71904d8002f8b6bc66dd9c48a6e"),
    ("solana", "USDT", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"),
    ("solana", "USDC", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"),
)

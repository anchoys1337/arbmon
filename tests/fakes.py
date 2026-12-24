from __future__ import annotations

from typing import Any

from tests.helpers import ONE, USDT_ETH


def coin(name: str, contract: str, *, dep: bool = True, wd: bool = True, fee: str = "1",
         network: str = "ETH", confirmations: int = 12) -> dict[str, Any]:
    """Одна валюта в формате capital-config Binance/MEXC (оба парсера читают этот словарь)."""
    return {"coin": name, "networkList": [{
        "network": network, "netWork": network, "depositEnable": dep, "withdrawEnable": wd,
        "withdrawFee": fee, "withdrawMin": "0", "withdrawMax": "100000000",
        "minConfirm": confirmations, "contractAddress": contract, "contract": contract,
    }]}


class FakeExchange:
    """ccxt-подобная биржа только с теми вызовами, что делает pipeline; id: binance или mexc."""

    def __init__(self, exchange_id: str, *, bid: str, ask: str, depth: str = "1000000",
                 one_dep: bool = True, one_wd: bool = True, fee: str = "120") -> None:
        self.id = exchange_id
        self.markets: dict[str, Any] = {"ONE/USDT": {
            "spot": True, "quote": "USDT", "baseId": "ONE", "taker": 0.001, "active": True}}
        self.currencies = [coin("USDT", USDT_ETH),
                           coin("ONE", ONE, dep=one_dep, wd=one_wd, fee=fee)]
        self.tickers: dict[str, Any] = {"ONE/USDT": {
            "bid": float(bid), "ask": float(ask), "quoteVolume": 50_000.0}}
        self.book = {"bids": [[float(bid), float(depth)]], "asks": [[float(ask), float(depth)]]}
        self.closed = False

    def set_one(self, *, dep: bool | None = None, wd: bool | None = None) -> None:
        net = self.currencies[1]["networkList"][0]
        if dep is not None:
            net["depositEnable"] = dep
        if wd is not None:
            net["withdrawEnable"] = wd

    async def load_markets(self, reload: bool = False) -> dict[str, Any]:
        return self.markets

    async def fetch_tickers(self) -> dict[str, Any]:
        return self.tickers

    async def fetch_order_book(self, symbol: str, limit: int | None = None) -> dict[str, Any]:
        return self.book

    async def sapi_get_capital_config_getall(self, params: dict[str, Any]) -> Any:  # binance
        return self.currencies

    async def spot_private_get_capital_config_getall(self, params: dict[str, Any]) -> Any:  # mexc
        return self.currencies

    async def close(self) -> None:
        self.closed = True

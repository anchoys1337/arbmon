from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum

from arbmon.core.models import EdgeStatus, Listing, NetworkKey
from arbmon.engine.state import MarketState
from arbmon.registry.addresses import family_of_chain, normalize_contract


@dataclass(frozen=True, slots=True)
class Venue:
    listing: Listing
    key: NetworkKey


@dataclass(frozen=True, slots=True)
class Route:
    chain: str
    contract: str
    buy: Venue
    sell: Venue

    @property
    def route_key(self) -> str:
        b, s = self.buy.listing, self.sell.listing
        # маршрут = (buy, transfer edge, sell) (spec §6.6): без кода сети два edge одной цепи схлопывались в один ключ
        return (
            f"{b.exchange}:{b.symbol}@{self.buy.key.network_code}>{self.chain}:{self.contract}"
            f">{s.exchange}:{s.symbol}@{self.sell.key.network_code}"
        )

    @property
    def group_key(self) -> str:
        # один алерт на (актив, продающая биржа) (spec §3.5): ключ по symbol заводил
        # два алерта на один актив, когда он одновременно котируется и в USDT, и в USDC
        return f"{self.sell.listing.exchange}:{self.sell.listing.base_id.upper()}"

    @property
    def asset_key(self) -> str:
        return f"{self.chain}:{self.contract}"


class RouteKind(StrEnum):
    LIVE = "LIVE"
    WATCH = "WATCH"
    BLOCKED = "BLOCKED"


def build_routes(state: MarketState) -> list[Route]:
    by_base: dict[tuple[str, str], list[Listing]] = defaultdict(list)
    for exchange, listings in state.listings.items():
        for lst in listings.values():
            if lst.active:
                by_base[(exchange, lst.base_id.casefold())].append(lst)
    index: dict[tuple[str, str], list[Venue]] = defaultdict(list)
    for key, net in state.tracker.states().items():
        chain = state.alias_map.chain_for(key.exchange, key.network_code)
        if chain is None or chain not in state.enabled_chains:
            continue
        contract = normalize_contract(family_of_chain(chain), net.contract)
        if contract is None:
            continue
        for lst in by_base.get((key.exchange, key.currency_id.casefold()), []):
            index[(chain, contract)].append(Venue(lst, key))
    routes: list[Route] = []
    for (chain, contract), venues in index.items():
        for buy in venues:
            for sell in venues:
                if buy.listing.exchange != sell.listing.exchange:
                    routes.append(Route(chain, contract, buy, sell))
    return routes


def classify(route: Route, state: MarketState) -> tuple[RouteKind, EdgeStatus, EdgeStatus]:
    withdraw = state.edge_status(route.buy.key, "withdraw")
    deposit = state.edge_status(route.sell.key, "deposit")
    blocked = sum(1 for s in (withdraw, deposit) if not s.usable)
    kind = RouteKind.LIVE if blocked == 0 else RouteKind.WATCH if blocked == 1 else RouteKind.BLOCKED
    return kind, withdraw, deposit

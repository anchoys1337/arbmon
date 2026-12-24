from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping

from arbmon.core.models import RawNetworkRow
from arbmon.registry.addresses import anchor_chain, normalize_contract
from arbmon.registry.chains import CHAINS, EVM, SVM

IGNORE = "ignore"


class NetworkAliasMap:
    def __init__(
        self,
        mapping: dict[tuple[str, str], str],
        unknown: dict[str, set[str]],
        conflicts: dict[tuple[str, str], set[str]],
        weak: set[tuple[str, str]] | None = None,
    ) -> None:
        self._mapping = mapping
        self._unknown = unknown
        self._conflicts = conflicts
        self._weak = set(weak or ())

    @classmethod
    def derive(
        cls, rows: Iterable[RawNetworkRow], overrides: Mapping[str, Mapping[str, str]]
    ) -> NetworkAliasMap:
        votes: dict[tuple[str, str], set[str]] = defaultdict(set)
        contract_like: dict[str, set[str]] = defaultdict(set)
        support: Counter[tuple[str, str]] = Counter()
        for r in rows:
            chain = anchor_chain(r.contract)
            if chain is not None:
                votes[(r.exchange, r.network_code)].add(chain)
                support[(r.exchange, r.network_code)] += 1
            elif normalize_contract(EVM, r.contract) or normalize_contract(SVM, r.contract):
                contract_like[r.exchange].add(r.network_code)
        mapping: dict[tuple[str, str], str] = {}
        conflicts: dict[tuple[str, str], set[str]] = {}
        for key, chains in votes.items():
            if len(chains) == 1:
                mapping[key] = next(iter(chains))
            else:
                conflicts[key] = set(chains)
        ignored: set[tuple[str, str]] = set()
        overridden: set[tuple[str, str]] = set()
        for exchange, codes in overrides.items():
            for code, chain in codes.items():
                key = (exchange, code)
                overridden.add(key)
                conflicts.pop(key, None)
                if chain == IGNORE:
                    ignored.add(key)
                    mapping.pop(key, None)
                else:
                    # опечатка в id сети в конфиге иначе молча даст маршрут в несуществующую сеть
                    if chain not in CHAINS:
                        raise ValueError(f"network_alias_overrides: {exchange}/{code} -> unknown chain id {chain!r}")
                    mapping[key] = chain
        unknown: dict[str, set[str]] = {}
        for exchange, like_codes in contract_like.items():
            missing = {c for c in like_codes if (exchange, c) not in mapping and (exchange, c) not in ignored}
            if missing:
                unknown[exchange] = missing
        weak = {key for key in mapping if key not in overridden and support[key] == 1}
        return cls(mapping, unknown, conflicts, weak)

    def chain_for(self, exchange: str, code: str) -> str | None:
        return self._mapping.get((exchange, code))

    def unknown_codes(self) -> dict[str, set[str]]:
        return {k: set(v) for k, v in self._unknown.items()}

    def conflicts(self) -> dict[tuple[str, str], set[str]]:
        return {k: set(v) for k, v in self._conflicts.items()}

    def mapped(self) -> dict[tuple[str, str], str]:
        return dict(self._mapping)

    def weak_mappings(self) -> set[tuple[str, str]]:
        return set(self._weak)

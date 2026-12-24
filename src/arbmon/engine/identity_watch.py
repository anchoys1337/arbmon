from __future__ import annotations

from collections import defaultdict
from html import escape

from arbmon.engine.state import MarketState
from arbmon.registry.addresses import family_of_chain, normalize_contract

_MAX_ITEMS = 20  # чтобы одно сообщение Telegram оставалось читаемым


class IdentityWatch:
    """Админ-уведомления из spec §3.1.7 (неизвестные коды сетей) и §3.1.10 (TICKER_COLLISION)."""

    def __init__(self, state: MarketState) -> None:
        self._state = state
        self._seen_unknown: set[tuple[str, str]] = set()
        self._seen_collisions: set[tuple[str, str]] | None = None

    def _collisions(self) -> set[tuple[str, str]]:
        contracts: dict[tuple[str, str], set[str]] = defaultdict(set)
        for key, net in self._state.tracker.states().items():
            chain = self._state.alias_map.chain_for(key.exchange, key.network_code)
            if chain is None:
                continue
            contract = normalize_contract(family_of_chain(chain), net.contract)
            if contract is not None:
                contracts[(key.currency_id.upper(), chain)].add(contract)
        return {pair for pair, found in contracts.items() if len(found) > 1}

    def check(self) -> list[str]:
        notices: list[str] = []
        unknown = {(ex, code) for ex, codes in self._state.alias_map.unknown_codes().items()
                   for code in codes}
        new_unknown = sorted(unknown - self._seen_unknown)
        self._seen_unknown |= unknown
        if new_unknown:
            listed = ", ".join(f"{escape(ex)}:{escape(code)}" for ex, code in new_unknown[:_MAX_ITEMS])
            more = f" и ещё {len(new_unknown) - _MAX_ITEMS}" if len(new_unknown) > _MAX_ITEMS else ""
            notices.append(f"❓ неизвестные коды сетей, маршрутов через них нет: {listed}{more}. "
                           "Добавь алиас или \"ignore\" в network_alias_overrides "
                           "(полный список: arbmon network-codes)")
        collisions = self._collisions()
        if self._seen_collisions is None:
            # Первый взгляд: не связанные токены с одинаковым тикером — это нормально, важны только новые пары.
            self._seen_collisions = collisions
            return notices
        new = sorted(collisions - self._seen_collisions)
        self._seen_collisions |= collisions
        if new:
            # то же "и ещё N", что и у неизвестных кодов — иначе при массовой миграции
            # десятков токенов сообщение обрезается молча, без сигнала, что список неполный
            more = f" и ещё {len(new) - _MAX_ITEMS}" if len(new) > _MAX_ITEMS else ""
            notices.append("\n".join(
                f"⚠️ TICKER_COLLISION {escape(base)} ({escape(chain)}): у бирж разные контракты, "
                f"это разные активы и маршрута нет. Часто это незавершённая миграция: "
                f"/check {escape(base)}"
                for base, chain in new[:_MAX_ITEMS]) + more)
        return notices

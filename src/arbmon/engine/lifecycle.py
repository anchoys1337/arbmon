from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from arbmon.config import Thresholds
from arbmon.core.models import NetworkKey, StatusEvent
from arbmon.engine.filters import Gate, GateCounter
from arbmon.engine.routes import Route
from arbmon.engine.screener import Candidate
from arbmon.engine.verifier import Opportunity
from arbmon.storage.repositories import MuteRepo, RouteState, RouteStateRepo

_RANK = {None: 0, "MEDIUM": 1, "HIGH": 2}
_REOPEN_RESET_S = 3600.0
_WATCH_EVERY_S = 86_400.0
_TOP_N = 3


@dataclass(frozen=True, slots=True)
class AlertGroup:
    group_key: str
    opportunities: tuple[Opportunity, ...]
    watch_since: dict[str, float]

    @property
    def confidence(self) -> str:
        return "HIGH" if any(o.confidence == "HIGH" for o in self.opportunities) else "MEDIUM"


def mute_keys(route: Route) -> list[str]:
    return [f"group:{route.group_key}", f"base:{route.sell.listing.base_id.upper()}"]


def top_routes(opps: Iterable[Opportunity], n: int = _TOP_N) -> list[Opportunity]:
    """Лучшие n по net_usd, но лучший HIGH-маршрут всегда среди них и показывается первым."""
    by_net = sorted(opps, key=lambda o: o.point.net_usd, reverse=True)
    top = by_net[:n]
    best_high = next((o for o in by_net if o.confidence == "HIGH"), None)
    if best_high is not None and all(o.route.route_key != best_high.route.route_key for o in top):
        top = [*top[: n - 1], best_high]
    # группа "HIGH, если есть HIGH": шапка (rank 0) и precision должны описывать HIGH-маршрут,
    # а не MEDIUM с неизвестной комиссией, чей net завышен
    return sorted(top, key=lambda o: (o.confidence != "HIGH", -o.point.net_usd))


class Lifecycle:
    def __init__(self, thresholds: Thresholds, repo: RouteStateRepo, mutes: MuteRepo) -> None:
        self._t = thresholds
        self._repo = repo
        self._mutes = mutes
        self._states: dict[str, RouteState] = {}
        self._active: dict[str, Opportunity] = {}
        self._by_edge: dict[NetworkKey, set[str]] = defaultdict(set)
        self._edge_event_at: dict[NetworkKey, float] = {}
        self.counter = GateCounter()

    async def load(self) -> None:
        self._states = await self._repo.load_all()

    def active(self) -> list[Opportunity]:
        return list(self._active.values())

    def _index(self, route: Route) -> None:
        for key in (route.buy.key, route.sell.key):
            self._by_edge[key].add(route.route_key)

    def on_status_event(self, event: StatusEvent, now: float) -> None:
        key = event.key
        if key is None:
            return
        # запоминаем и для ещё не проиндексированных маршрутов: после рестарта прогревочный
        # опрос шлёт события раньше, чем _by_edge вообще заполнится
        self._edge_event_at[key] = now
        for route_key in self._by_edge.get(key, set()):
            state = self._states.get(route_key)
            if state is not None:
                state.chronic_since = now  # сохранится со следующей пачкой

    def _top(self, group_key: str, now: float) -> list[Opportunity]:
        chronic_s = self._t.chronic_hours * 3600
        fresh_s = 2 * self._t.active_reverify_s
        members = [
            o for o in self._active.values()
            if o.route.group_key == group_key
            and self._states[o.route.route_key].state == "ACTIVE"
            # хронический маршрут подавлен (spec §6.6) и не должен возглавлять чужой алерт
            and now - self._states[o.route.route_key].chronic_since <= chronic_s
            # маршрут с постоянным Gate.ERROR остаётся ACTIVE и не хроническим, но его
            # Opportunity в _active не обновляется — без этого фильтра алерт группы показал бы его
            # с давно устаревшим net, пока сосед по группе продолжает переверифицироваться
            and now - o.verified_at <= fresh_s
        ]
        return top_routes(members)

    async def on_verified(self, opps: Iterable[Opportunity], now: float) -> list[AlertGroup]:
        chronic_s = self._t.chronic_hours * 3600
        triggered: dict[str, set[str]] = defaultdict(set)
        dirty: dict[str, RouteState] = {}
        for opp in opps:
            route = opp.route
            key = route.route_key
            self._index(route)
            state = self._states.get(key)
            if state is None:
                state = RouteState(key, route.group_key, "ACTIVE", now, now, now)
            elif state.state != "ACTIVE":
                # WATCH -> ACTIVE — момент разблокировки (кейс $ONE): всегда свежая возможность.
                if state.state == "WATCH" or now - state.last_seen_at >= _REOPEN_RESET_S:
                    state.chronic_since = now
                state.state = "ACTIVE"
            # событие статуса могло прийти до того, как этот маршрут попал в _by_edge
            # (сразу после рестарта) — подхватываем его здесь, а не только в on_status_event
            latest_event = max(self._edge_event_at.get(route.buy.key, 0.0),
                               self._edge_event_at.get(route.sell.key, 0.0))
            if latest_event > state.chronic_since:
                state.chronic_since = latest_event
            state.last_seen_at = now
            self._states[key] = state
            self._active[key] = opp
            dirty[key] = state
            if now - state.chronic_since > chronic_s:
                self.counter.reject(Gate.CHRONIC)
                continue
            if self._mutes.is_muted(mute_keys(route), now):
                self.counter.reject(Gate.DEDUP)
                continue
            grew = (
                state.last_alert_net_pct is None
                or opp.point.net_pct >= state.last_alert_net_pct + self._t.realert_delta_pp
                # неизвестная строка уверенности (напр. "LOW") не должна ронять сравнение
                or _RANK.get(opp.confidence, 0) > _RANK.get(state.last_alert_confidence, 0)
            )
            if now < state.cooldown_until and not grew:
                self.counter.reject(Gate.DEDUP)
                continue
            triggered[route.group_key].add(key)
        groups: list[AlertGroup] = []
        for group_key in sorted(triggered):
            trigger_keys = triggered[group_key]
            members = self._top(group_key, now)
            member_keys = {o.route.route_key for o in members}
            # прошёл гейты, но не попал в топ-3 по net_usd: без этого он пересылал бы тот же
            # алерт на каждой сверке, ведь его cooldown/last-alert никогда не записываются
            hidden = trigger_keys - member_keys
            for _ in hidden:
                self.counter.reject(Gate.DEDUP)
            if not (trigger_keys & member_keys):
                continue
            watch_since: dict[str, float] = {}
            for o in members:
                st = self._states[o.route.route_key]
                st.cooldown_until = now + self._t.cooldown_s
                if o.route.route_key in trigger_keys:
                    st.last_alert_net_pct = o.point.net_pct
                    st.last_alert_confidence = o.confidence
                else:
                    # не сам вырос, но попал в отправленный алерт: нельзя занижать его базу —
                    # иначе на следующей сверке он выглядел бы "выросшим" и слал бы алерт заново
                    prev_pct = st.last_alert_net_pct
                    st.last_alert_net_pct = (
                        o.point.net_pct if prev_pct is None else max(prev_pct, o.point.net_pct)
                    )
                    if _RANK.get(o.confidence, 0) > _RANK.get(st.last_alert_confidence, 0):
                        st.last_alert_confidence = o.confidence
                if st.watch_since is not None:
                    watch_since[st.route_key] = st.watch_since
                    st.watch_since = None
                dirty[st.route_key] = st
            groups.append(AlertGroup(group_key, tuple(members), watch_since))
        if dirty:
            await self._repo.upsert(dirty.values())
        return groups

    async def alert_undelivered(
        self, route_keys: Iterable[str], now: float, *,
        watch_since: Mapping[str, float] | None = None,
    ) -> None:
        # Telegram так и не принял алерт: его cooldown не должен глушить следующую сверку,
        # иначе сбой доставки молча съел бы возможность на весь cooldown
        restore = watch_since or {}
        dirty: list[RouteState] = []
        for key in route_keys:
            state = self._states.get(key)
            if state is None:
                continue
            changed = False
            if state.cooldown_until > now:
                state.cooldown_until = 0.0
                changed = True
            # повтор — та же возможность, которую пользователь не увидел: строка "был в WATCH"
            # должна вернуться; закрытый с тех пор маршрут откроется уже новой возможностью
            since = restore.get(key)
            if since is not None and state.state == "ACTIVE" and state.watch_since is None:
                state.watch_since = since
                changed = True
            if changed:
                dirty.append(state)
        if dirty:
            await self._repo.upsert(dirty)

    async def on_unprofitable(self, route_key: str, now: float) -> None:
        await self.close_route(route_key, now)

    async def close_route(self, route_key: str, now: float) -> None:
        self._active.pop(route_key, None)
        state = self._states.get(route_key)
        if state is not None and state.state == "ACTIVE":
            state.state = "CLOSED"
            # как и в close_missing: наблюдали отсутствие/невыгодность именно сейчас — иначе после
            # рестарта reopen-разрыв посчитали бы от устаревшей отметки и ложно сняли бы хронику
            state.last_seen_at = now
            await self._repo.upsert([state])

    async def close_missing(self, present_route_keys: set[str], now: float) -> None:
        # после load() _active пуст: маршрут, ушедший ACTIVE в базу при остановке, иначе никогда
        # бы не закрылся, reopen-сброс так и не сработал бы, и его следующее окно спустя
        # chronic_hours после рестарта ошибочно сочли бы хроникой
        stale = [
            state for key, state in self._states.items()
            if state.state == "ACTIVE" and key not in present_route_keys
        ]
        if not stale:
            return
        for state in stale:
            self._active.pop(state.route_key, None)
            state.state = "CLOSED"
            # отсутствие считаем с этого момента: иначе долгий простой между остановкой и первым
            # циклом после рестарта сойдёт за настоящий reopen-разрыв и ложно снимет хронику
            state.last_seen_at = now
        await self._repo.upsert(stale)

    async def on_watch(self, candidates: Iterable[Candidate], now: float) -> list[Candidate]:
        notify: list[Candidate] = []
        dirty: list[RouteState] = []
        for cand in candidates:
            route = cand.route
            self._index(route)
            state = self._states.get(route.route_key)
            if state is None:
                state = RouteState(route.route_key, route.group_key, "WATCH", now, now, now)
                self._states[route.route_key] = state
            if state.state == "ACTIVE":
                self._active.pop(route.route_key, None)
            state.state = "WATCH"
            state.last_seen_at = now
            if state.watch_since is None:
                state.watch_since = now
            if self._mutes.is_muted(mute_keys(route), now):
                dirty.append(state)
                continue
            if state.watch_notified_at is None or now - state.watch_notified_at >= _WATCH_EVERY_S:
                state.watch_notified_at = now
                notify.append(cand)
            dirty.append(state)
        if dirty:
            await self._repo.upsert(dirty)
        return notify

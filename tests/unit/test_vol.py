from __future__ import annotations

from decimal import Decimal

from arbmon.core.vol import MidHistory


def test_sigma_none_without_enough_minutes() -> None:
    h = MidHistory()
    for i in range(10):
        h.add(i * 60.0, Decimal(100))
    assert h.sigma_1m_pct() is None


def test_sigma_of_alternating_one_percent_moves() -> None:
    h = MidHistory()
    for i in range(31):
        h.add(i * 60.0 + 5, Decimal(101) if i % 2 else Decimal(100))
    sigma = h.sigma_1m_pct()
    assert sigma is not None and 0.9 < sigma < 1.1


def test_old_points_are_evicted_and_bad_mid_ignored() -> None:
    h = MidHistory(max_age_s=600)
    for i in range(60):
        h.add(i * 60.0, Decimal(100))
    h.add(3600.0, Decimal(0))
    assert h.sigma_1m_pct(min_returns=5) == 0.0
    assert h.sigma_1m_pct(min_returns=11) is None  # в окне 600 с остаются только 10 минут


def test_five_second_ticks_compact_to_one_point_per_minute() -> None:
    h = MidHistory()
    last_tick_of_minute: dict[int, tuple[float, Decimal]] = {}
    now = 0.0
    for step in range(720):
        now += 5.0
        mid = Decimal(100) + Decimal(step % 13)
        h.add(now, mid)
        last_tick_of_minute[int(now // 60)] = (now, mid)
    assert len(h._points) <= 61  # тик раз в 5 с 1 ч -> не более одной точки на минуту

    h2 = MidHistory()
    for _, (ts, mid) in sorted(last_tick_of_minute.items()):
        h2.add(ts, mid)
    assert h.sigma_1m_pct() == h2.sigma_1m_pct()


def test_add_ignores_point_older_than_last_stored() -> None:
    h = MidHistory()
    h.add(120.0, Decimal(100))
    h.add(180.0, Decimal(110))
    points_before = list(h._points)
    sigma_before = h.sigma_1m_pct(min_returns=1)
    h.add(60.0, Decimal(999))  # старше уже сохранённой точки — должна быть проигнорирована
    assert list(h._points) == points_before
    assert h.sigma_1m_pct(min_returns=1) == sigma_before

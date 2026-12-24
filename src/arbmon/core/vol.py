from __future__ import annotations

import math
import statistics
from collections import deque
from decimal import Decimal
from itertools import pairwise


class MidHistory:
    def __init__(self, max_age_s: float = 3600.0) -> None:
        self._max_age_s = max_age_s
        self._points: deque[tuple[float, float]] = deque()

    def add(self, ts: float, mid: Decimal) -> None:
        if mid <= 0:
            return
        if self._points and ts < self._points[-1][0]:
            return  # точка старше уже сохранённой — не откатываем историю назад
        bucket = int(ts // 60)
        if self._points and int(self._points[-1][0] // 60) == bucket:
            self._points[-1] = (ts, float(mid))  # одна точка на минуту: тик раз в 5с на 16k листингов иначе ~1 ГБ/час
        else:
            self._points.append((ts, float(mid)))
        cutoff = ts - self._max_age_s
        while self._points and self._points[0][0] < cutoff:
            self._points.popleft()

    def sigma_1m_pct(self, min_returns: int = 20) -> float | None:
        closes: dict[int, float] = {}
        for ts, mid in self._points:
            closes[int(ts // 60)] = mid  # последняя mid внутри каждой минуты
        minutes = sorted(closes)
        returns = [
            math.log(closes[b] / closes[a]) for a, b in pairwise(minutes) if b - a == 1
        ]
        if len(returns) < min_returns or len(returns) < 2:
            return None
        return statistics.stdev(returns) * 100

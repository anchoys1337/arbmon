from __future__ import annotations

from decimal import Decimal


def required_pct(
    min_net_pct: Decimal,
    vol_k: Decimal,
    sigma_1m_pct: float | None,
    default_sigma_pct: Decimal,
    eta_s: float,
) -> Decimal:
    sigma = Decimal(str(sigma_1m_pct)) if sigma_1m_pct is not None else default_sigma_pct
    eta_min = Decimal(str(max(eta_s, 0.0) / 60))
    # Цена продолжает двигаться, пока токены в пути: требуем маржу, растущую как sigma*sqrt(t).
    return max(min_net_pct, vol_k * sigma * eta_min.sqrt())

from __future__ import annotations

import re
from decimal import Decimal

# Листинги вроде 1000SATS / 1MBABYDOGE торгуют пакетом токенов за единицу; депозиты пересчитываются.
_PREFIX_RE = re.compile(r"^(1000000|100000|10000|1000|1M)(?=[A-Z])")


def prefix_multiplier(currency_id: str) -> int:
    match = _PREFIX_RE.match(currency_id.upper())
    if match is None:
        return 1
    prefix = match.group(1)
    return 1_000_000 if prefix == "1M" else int(prefix)


def power_of_ten_mismatch(
    ratio: Decimal, *, tolerance: Decimal = Decimal("0.15"), min_power: int = 2
) -> int | None:
    # без float: цена-мусор вне диапазона float (1E309, 1E-400) иначе роняет скринер
    if not ratio.is_finite() or ratio <= 0:
        return None
    k = int(ratio.log10().to_integral_value())
    if abs(k) < min_power:
        return None
    relative = abs(ratio / (Decimal(10) ** k) - 1)
    return k if relative <= tolerance else None

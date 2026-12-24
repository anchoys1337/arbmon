from __future__ import annotations

from decimal import Decimal as D

from arbmon.config import ChainConfig
from arbmon.engine.eta import estimate_eta_s, eta_bucket
from arbmon.engine.margin import required_pct


def test_required_pct_grows_with_sigma_and_eta() -> None:
    assert required_pct(D(3), D(2), 1.0, D(1), 15 * 60).quantize(D("0.01")) == D("7.75")
    assert required_pct(D(3), D(2), 0.1, D(1), 60) == D(3)  # нижний порог (floor) побеждает
    assert required_pct(D(3), D(2), None, D(1), 4 * 60) == D(4)  # сигма по умолчанию 1 %


def test_eta_and_bucket() -> None:
    eth = ChainConfig(id="ethereum", block_time_s=12, default_confirmations=12)
    assert estimate_eta_s(15, 64, eth) == 15 * 60 + 64 * 12
    assert estimate_eta_s(3, None, eth) == 3 * 60 + 12 * 12
    assert estimate_eta_s(3, None, None) == 3 * 60 + 12 * 12
    assert estimate_eta_s(-20, 12, eth) == 0.0  # отрицательный ETA не должен съедать маржу волатильности
    assert [eta_bucket(s) for s in (299, 300, 1799, 1800)] == ["FAST", "MED", "MED", "SLOW"]

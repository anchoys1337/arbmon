from __future__ import annotations

import json
from pathlib import Path

import pytest

from arbmon.recorder.replay import replay_currencies

REPLAY_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "replay"
CASES = sorted(REPLAY_DIR.glob("*/meta.json"))


@pytest.mark.parametrize("meta_path", CASES or [None],
                         ids=lambda p: p.parent.name if p is not None else "no-cases")
def test_recorded_real_flip_replays_to_expected_events(meta_path: Path | None) -> None:
    if meta_path is None:
        pytest.skip("no real replay case yet: capture one during the shadow run "
                    "(deploy/SHADOW_RUN.md, section 5)")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    events = replay_currencies(meta_path.parent / meta["recording"])
    for want in meta["expect"]:
        hits = [e for e in events if e.kind.value == want["kind"]
                and e.currency_id == want["currency_id"] and e.network_code == want["network_code"]]
        assert len(hits) == want.get("count", 1), (want, [(e.kind.value, e.at) for e in hits])
    storms = [e for e in events if e.kind.value in ("MASS_FLIP", "FLAG_UNRELIABLE")]
    assert not storms or meta.get("allow_mass_flip", False)

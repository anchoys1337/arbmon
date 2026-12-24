from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from arbmon.core.clock import FakeClock
from arbmon.core.models import StatusEvent
from arbmon.recorder.recorder import read_records
from arbmon.sources.cex.parsers import parse_currencies
from arbmon.sources.cex.wallet_status import WalletStatusTracker


def replay_currencies(
    path: Path, *, wallet_poll_s: float = 30.0, confirm_polls: int = 2
) -> list[StatusEvent]:
    """Прогоняет записанные снимки валют через свежий трекер так же, как их видел бы живой поллер.

    Валюты записываются только при изменении, поэтому снимок оставался актуальным до следующей
    записи: он применяется по разу на каждый опрос кошелька, который покрывал, но не больше
    confirm_polls раз (этого достаточно, чтобы подтвердить изменение). Первая запись — база,
    как первый опрос при чистом старте.
    """
    records = [r for r in read_records(path) if r["kind"] == "currencies"]
    if not records:
        return []
    clock = FakeClock(records[0]["ts"])
    tracker = WalletStatusTracker(clock, confirm_polls=confirm_polls)
    events: list[StatusEvent] = []
    for i, rec in enumerate(records):
        last = i + 1 == len(records)
        until = rec["ts"] + confirm_polls * wallet_poll_s if last else records[i + 1]["ts"]
        polls = max(1, min(confirm_polls, round((until - rec["ts"]) / wallet_poll_s)))
        rows = parse_currencies(rec["source"], rec["payload"])
        for n in range(polls):
            clock.advance(max(0.0, rec["ts"] + n * wallet_poll_s - clock.now()))
            events.extend(tracker.apply(rec["source"], rows))
    return events


def format_replay(events: list[StatusEvent]) -> str:
    if not events:
        return "событий нет"
    return "\n".join(
        f"{datetime.fromtimestamp(e.at, UTC):%Y-%m-%d %H:%M:%S} {e.kind.value} {e.exchange} "
        f"{e.currency_id or ''} {e.network_code or ''} {e.detail}".rstrip()
        for e in events
    )

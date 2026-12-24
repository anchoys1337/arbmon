from __future__ import annotations

import asyncio
import json

import pytest

from arbmon.core.clock import FakeClock
from arbmon.core.ratelimit import TokenBucket
from arbmon.core.supervisor import supervise
from arbmon.logs import configure_logging


def test_fake_clock_advances_both_clocks() -> None:
    clock = FakeClock(start=100.0)
    clock.advance(5)
    assert clock.now() == 105.0
    assert clock.monotonic() == 5.0


def test_token_bucket_enforces_rate() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate_per_s=18 / 60, capacity=1, clock=clock)
    assert bucket.try_acquire()
    assert not bucket.try_acquire()
    assert bucket.delay_until_available() == pytest.approx(60 / 18)
    clock.advance(60 / 18)
    assert bucket.try_acquire()


def test_token_bucket_rejects_bad_params() -> None:
    with pytest.raises(ValueError):
        TokenBucket(rate_per_s=0, capacity=1, clock=FakeClock())


async def test_supervise_restarts_with_growing_backoff() -> None:
    calls = 0
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async def flaky() -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise RuntimeError("boom")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await supervise("flaky", flaky, min_backoff=1.0, max_backoff=60.0, sleep=fake_sleep)
    assert calls == 3
    assert 1.0 <= sleeps[0] <= 1.1
    assert 2.0 <= sleeps[1] <= 2.2


async def test_supervise_resets_backoff_after_a_healthy_run() -> None:
    elapsed = [0.0]
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async def flaky() -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            elapsed[0] += 3600  # третий запуск работал час перед следующей ошибкой
        if calls <= 3:
            raise RuntimeError("boom")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await supervise("flaky", flaky, sleep=fake_sleep, now=lambda: elapsed[0])
    assert [round(s) for s in sleeps] == [1, 2, 1]


def test_logging_emits_json(capsys: pytest.CaptureFixture[str]) -> None:
    import structlog

    configure_logging("INFO", json_output=True)
    structlog.get_logger().info("probe", answer=42)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["event"] == "probe"
    assert payload["answer"] == 42
    assert payload["level"] == "info"

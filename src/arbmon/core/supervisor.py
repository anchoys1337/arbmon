from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable

import structlog

Sleep = Callable[[float], Awaitable[None]]


async def supervise(
    name: str,
    factory: Callable[[], Awaitable[None]],
    *,
    min_backoff: float = 1.0,
    max_backoff: float = 60.0,
    sleep: Sleep = asyncio.sleep,
    now: Callable[[], float] = time.monotonic,
) -> None:
    log = structlog.get_logger().bind(task=name)
    backoff = min_backoff
    while True:
        started = now()
        try:
            await factory()
            # Циклы предполагаются бесконечными; чистый выход — это тоже перезагрузка.
            log.warning("task_returned_restarting")
            backoff = min_backoff
            await sleep(min_backoff)
        except asyncio.CancelledError:
            raise
        except Exception:
            if now() - started >= max_backoff:
                # Цикл, работавший нормально и затем попавший на новый, не связанный отказ (timeout API):
                # без сброса, неделя редких таймаутов оставила бы каждый перезапуск на 60 с
                # и цены устаревали бы на минуту каждый раз.
                backoff = min_backoff
            log.exception("task_crashed", backoff_s=backoff)
            await sleep(backoff + random.uniform(0, backoff * 0.1))
            backoff = min(max_backoff, backoff * 2)


async def every(
    interval_s: float, fn: Callable[[], Awaitable[None]], *, sleep: Sleep = asyncio.sleep
) -> None:
    while True:
        await fn()
        await sleep(interval_s)

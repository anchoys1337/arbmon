from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import aiosqlite
import structlog

from arbmon.alerts.queue import ChatKind, OutgoingMessage, Sender, TelegramQueue
from arbmon.alerts.telegram import AiogramSender, LogSender, make_bot
from arbmon.config import AppConfig, Secrets
from arbmon.core.clock import Clock
from arbmon.core.supervisor import every, supervise
from arbmon.recorder.recorder import RecordingSink
from arbmon.storage.db import connect, migrate

_FLUSH_TIMEOUT_S = 5.0  # systemd ждёт остановки 90 с; дольше тянуть с недоступным Telegram незачем


def run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    if sys.platform == "win32":
        # aiodns (зависимость aiohttp) не может работать на Proactor loop.
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def heartbeat_text(started_at: float, now: float) -> str:
    # now — настенные часы: NTP может сдвинуть их назад
    minutes = max(0, int((now - started_at) // 60))
    return f"💓 arbmon alive · uptime {minutes // 60}h{minutes % 60:02d}m"


class App:
    def __init__(
        self,
        config: AppConfig,
        secrets: Secrets,
        clock: Clock,
        db: aiosqlite.Connection,
        queue: TelegramQueue,
        sink: RecordingSink,
        bot: Any | None,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.clock = clock
        self.db = db
        self.queue = queue
        self.sink = sink
        self._bot = bot
        self._tasks: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        self.started_at = clock.now()
        self.log = structlog.get_logger().bind(component="app")

    @classmethod
    async def create(cls, config: AppConfig, secrets: Secrets, clock: Clock) -> App:
        db = await connect(secrets.db_path)
        bot = None
        try:
            await migrate(db)
            sender: Sender
            if secrets.telegram_token is not None:
                bot = make_bot(secrets.telegram_token.get_secret_value())
                sender = AiogramSender(bot)
            else:
                sender = LogSender()
            chat_ids = {
                ChatKind.ALERTS: secrets.tg_alerts_chat,
                ChatKind.EVENTS: secrets.tg_events_chat,
                ChatKind.ADMIN: secrets.tg_admin_chat,
            }
            if bot is None:
                # без токена LogSender печатает всё в лог; незаданный чат иначе выбросил бы сообщение
                # как «не настроен», и локальный запуск без Telegram молчал бы про алерты
                chat_ids = {
                    kind: chat_id if chat_id is not None else -(i + 1)
                    for i, (kind, chat_id) in enumerate(chat_ids.items())
                }
            queue = TelegramQueue(
                sender, chat_ids, clock, max_per_min=config.thresholds.telegram_max_msg_per_min
            )
            sink = RecordingSink(
                secrets.recordings_dir,
                clock,
                enabled=config.recording.enabled,
                sampled_every_s=config.recording.tickers_every_s,
                retention_days=config.recording.retention_days,
            )
            app = cls(config, secrets, clock, db, queue, sink, bot)
            app._add_base_tasks()
            return app
        except BaseException:
            # App ещё не создан, App.close() недоступен: без этого утекут поток aiosqlite и сессия бота.
            if bot is not None:
                await bot.session.close()
            await db.close()
            raise

    @property
    def bot(self) -> Any | None:
        return self._bot

    def add_task(self, name: str, factory: Callable[[], Awaitable[None]]) -> None:
        self._tasks.append((name, factory))

    def _add_base_tasks(self) -> None:
        async def heartbeat() -> None:
            self.queue.put(
                OutgoingMessage(ChatKind.ADMIN, heartbeat_text(self.started_at, self.clock.now()))
            )

        async def cleanup() -> None:
            await asyncio.to_thread(self.sink.cleanup)

        hb_s = self.config.thresholds.heartbeat_every_min * 60
        self.add_task("telegram_queue", self.queue.run)
        self.add_task("heartbeat", lambda: every(hb_s, heartbeat))
        self.add_task("recorder_cleanup", lambda: every(86_400, cleanup))

    async def run(self) -> None:
        self.queue.put(OutgoingMessage(ChatKind.ADMIN, "🚀 arbmon started"))
        async with asyncio.TaskGroup() as tg:
            for name, factory in self._tasks:
                tg.create_task(supervise(name, factory), name=name)

    async def close(self) -> None:
        try:
            # алерт, поставленный в очередь перед SIGTERM, иначе пропал бы вместе с процессом
            await self.queue.flush(_FLUSH_TIMEOUT_S)
        finally:
            await self.db.close()
            if self._bot is not None:
                await self._bot.session.close()

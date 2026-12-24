from __future__ import annotations

import itertools
from typing import Any

import structlog
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions

from arbmon.alerts.queue import PermanentSendError, RetryAfterError

# повтор того же запроса эти ответы не исправит: бота выгнали, чат не найден, токен отозван,
# сломана разметка; сетевые сбои и 5xx остаются временными и уходят в backoff очереди
_PERMANENT = (TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError, TelegramNotFound)


def make_bot(token: str) -> Bot:
    return Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


class AiogramSender:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def send(
        self, chat_id: int, text: str, keyboard: Any | None, *, html: bool = True
    ) -> int:
        try:
            msg = await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML if html else None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramRetryAfter as exc:
            raise RetryAfterError(float(exc.retry_after)) from exc
        except _PERMANENT as exc:
            raise PermanentSendError(exc.message) from exc
        return msg.message_id


class LogSender:
    """Используется, когда токен бота не сконфигурирован (локальная разработка, shadow runs без Telegram)."""

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._log = structlog.get_logger().bind(component="log_sender")

    async def send(
        self, chat_id: int, text: str, keyboard: Any | None, *, html: bool = True
    ) -> int:
        self._log.info("telegram_message", chat_id=chat_id, text=text)
        return next(self._ids)

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendMessage

from arbmon.alerts.queue import PermanentSendError, RetryAfterError
from arbmon.alerts.telegram import AiogramSender

METHOD = SendMessage(chat_id=1, text="x")


class FakeBot:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(message_id=42)


@pytest.mark.parametrize(
    "error_cls",
    [TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError, TelegramNotFound],
)
async def test_permanent_telegram_errors_become_permanent_send_error(error_cls: type) -> None:
    error = error_cls(method=METHOD, message="Bad Request: can't parse entities: bad tag")
    with pytest.raises(PermanentSendError, match="can't parse entities") as info:
        await AiogramSender(FakeBot(error)).send(1, "x", None)  # type: ignore[arg-type]
    assert info.value.__cause__ is error


async def test_retry_after_is_mapped_and_other_errors_propagate() -> None:
    flood = TelegramRetryAfter(method=METHOD, message="flood", retry_after=7)
    with pytest.raises(RetryAfterError) as info:
        await AiogramSender(FakeBot(flood)).send(1, "x", None)  # type: ignore[arg-type]
    assert info.value.seconds == 7
    network = TelegramNetworkError(method=METHOD, message="ClientConnectorError: down")
    with pytest.raises(TelegramNetworkError):  # временная ошибка: решает очередь, а не отправитель
        await AiogramSender(FakeBot(network)).send(1, "x", None)  # type: ignore[arg-type]


async def test_plain_send_disables_parse_mode() -> None:
    bot = FakeBot()
    sender = AiogramSender(bot)  # type: ignore[arg-type]
    assert await sender.send(1, "<b>x</b>", None) == 42
    assert await sender.send(1, "x < y", None, html=False) == 42
    assert [c["parse_mode"] for c in bot.calls] == [ParseMode.HTML, None]

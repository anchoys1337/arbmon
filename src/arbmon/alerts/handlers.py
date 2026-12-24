from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from arbmon.alerts.formatter import parse_callback
from arbmon.alerts.queue import split_message

DENIED = "⛔ нет доступа"
_MAX_MUTE_H = 720  # опечатка вроде /mute ONE 99999999 не должна переполнить timestamp
_POPUP_LIMIT_UTF16_BYTES = 400  # лимит Telegram — 200 UTF-16 code unit по 2 байта каждый
_CHECK_COOLDOWN_S = 10.0


def _truncate_popup(text: str) -> str:
    # лимит всплывающего окна — в UTF-16 code unit, а не в питоновских символах: эмодзи вне
    # BMP (напр. 🔄) занимают по два; errors="ignore" убирает суррогат, если срез попал внутрь пары
    return text.encode("utf-16-le")[:_POPUP_LIMIT_UTF16_BYTES].decode("utf-16-le", errors="ignore")


async def answer_in_parts(answer: Callable[[str], Awaitable[object]], text: str) -> None:
    # /check по широко торгуемому токену или пересчёт длиннее лимита Telegram (4096):
    # такой ответ уходит несколькими сообщениями, а не падает целиком
    for part in split_message(text):
        await answer(part)


class CheckGate:
    """/check и 🔄 тянут стаканы бирж с общим лимитом запросов: частые повторы съели бы его у скана."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._next_at: dict[tuple[int, str], float] = {}
        self._lock = asyncio.Lock()

    async def run(self, user_id: int, command: str, work: Callable[[], Awaitable[str]]) -> str:
        wait_s = self._next_at.get((user_id, command), 0.0) - self._clock()
        if wait_s > 0:
            return _busy(wait_s)
        if self._lock.locked():
            return _busy(_CHECK_COOLDOWN_S)
        async with self._lock:
            # cooldown отсчитывается от запуска: отказ "занят" его не продлевает
            self._next_at[(user_id, command)] = self._clock() + _CHECK_COOLDOWN_S
            return await work()


def _busy(wait_s: float) -> str:
    return f"⏳ занят, повтори через {math.ceil(wait_s)} с"


async def _gated(
    gate: CheckGate | None, user_id: int, command: str, work: Callable[[], Awaitable[str]]
) -> str:
    return await work() if gate is None else await gate.run(user_id, command, work)


class BotServices(Protocol):
    async def recheck(self, alert_id: int) -> str: ...
    async def mute_alert(self, alert_id: int, hours: int) -> str: ...
    async def feedback(self, alert_id: int, ok: bool) -> str: ...
    async def status(self) -> str: ...
    async def check(self, arg: str) -> str: ...
    async def mute_symbol(self, symbol: str, hours: int) -> str: ...
    async def digest(self) -> str: ...


async def handle_callback(
    services: BotServices, allowed_ids: set[int], user_id: int, data: str,
    gate: CheckGate | None = None,
) -> str:
    if user_id not in allowed_ids:
        return DENIED
    parsed = parse_callback(data)
    if parsed is None:
        return "непонятная кнопка"
    action, alert_id, arg = parsed
    if action == "rc":
        return await _gated(gate, user_id, "rc", lambda: services.recheck(alert_id))
    if action == "mu":
        return await services.mute_alert(alert_id, min(max(arg or 1, 1), _MAX_MUTE_H))
    return await services.feedback(alert_id, arg == 1)


async def handle_command(
    services: BotServices, allowed_ids: set[int], user_id: int, command: str, args: str | None,
    gate: CheckGate | None = None,
) -> str | None:
    if user_id not in allowed_ids:
        return None  # молчим для посторонних: не раскрываем назначение бота
    if command == "status":
        return await services.status()
    if command == "digest":
        return await services.digest()
    if command == "check":
        if not args:
            return "использование: /check ONE"
        arg = args.strip()
        return await _gated(gate, user_id, "check", lambda: services.check(arg))
    if command == "mute":
        parts = (args or "").split()
        if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) == 0:
            return "использование: /mute ONE 6  (символ и часы)"
        return await services.mute_symbol(parts[0].upper(), min(int(parts[1]), _MAX_MUTE_H))
    return None


def build_router(services: BotServices, allowed_ids: set[int]) -> Router:
    router = Router()
    gate = CheckGate()

    @router.callback_query(F.data.startswith(("rc:", "mu:", "fb:")))
    async def on_callback(cb: CallbackQuery) -> None:
        reply = await handle_callback(services, allowed_ids, cb.from_user.id, cb.data or "", gate)
        if reply == DENIED or not isinstance(cb.message, Message):
            # сообщения старше 48 ч приходят как InaccessibleMessage: отвечаем всплывающим окном
            await cb.answer(_truncate_popup(reply), show_alert=True)
            return
        await cb.answer()
        await answer_in_parts(cb.message.answer, reply)

    # aiogram: Command принимает несколько имён; в обработчик попадает CommandObject как `command`
    @router.message(Command("status", "digest", "check", "mute"))
    async def on_command(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        reply = await handle_command(services, allowed_ids, message.from_user.id,
                                     command.command, command.args, gate)
        if reply is not None:
            await answer_in_parts(message.answer, reply)

    return router

from __future__ import annotations

import asyncio
import itertools
import re
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from html import escape, unescape
from typing import Any, Protocol

import structlog

from arbmon.core.clock import Clock
from arbmon.core.ratelimit import TokenBucket
from arbmon.logs import redact

# Telegram режет по 4096 символам уже разобранного текста; мы режем исходный HTML — с запасом
TEXT_LIMIT = 4000
_MERGE_CHUNK = 4000
_BACKOFF_FIRST_S = 5.0
_BACKOFF_MAX_S = 60.0
_QUEUE_CAP = 500
_OVERFLOW_NOTE_EVERY_S = 3600.0
_PARSE_ERROR = "can't parse entities"


class ChatKind(StrEnum):
    ALERTS = "alerts"
    EVENTS = "events"
    ADMIN = "admin"


_PRIORITY = (ChatKind.ALERTS, ChatKind.EVENTS, ChatKind.ADMIN)
# алерт старше 10 минут показывает уже неверные цены; события и админские заметки полезны дольше
_TTL_S = {ChatKind.ALERTS: 600.0, ChatKind.EVENTS: 3600.0, ChatKind.ADMIN: 3600.0}
# алерты не режем по числу: их ограничивает TTL, а потеря алерта из-за шумных событий недопустима
_CAPPED = (ChatKind.EVENTS, ChatKind.ADMIN)


class Sender(Protocol):
    async def send(
        self, chat_id: int, text: str, keyboard: Any | None, *, html: bool = True
    ) -> int: ...


class RetryAfterError(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"retry after {seconds}s")
        self.seconds = seconds


class PermanentSendError(Exception):
    """Telegram отверг именно это сообщение (400/401/403/404): тот же запрос не пройдёт и позже."""


@dataclass
class OutgoingMessage:
    kind: ChatKind
    text: str
    keyboard: Any | None = None
    on_sent: Callable[[int], Awaitable[None]] | None = None
    mergeable: bool = False
    on_dropped: Callable[[], Awaitable[None]] | None = None
    created_at: float = 0.0  # clock.monotonic() в момент put()
    html: bool = True


_TAG = re.compile(r"<[^>]+>")
_TOKEN = re.compile(r"<[^<>]*>|&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z]+);|[^<&]+|[<&]")


def utf16_len(text: str) -> int:
    # лимиты Telegram считаются в UTF-16 code unit: эмодзи вне BMP занимают по два
    return len(text.encode("utf-16-le")) // 2


def _plain_text(html_text: str) -> str:
    return unescape(_TAG.sub("", html_text))


def _cuts(text: str) -> list[int]:
    """Индексы, где разрез не попадает внутрь тега, сущности или незакрытого элемента."""
    cuts = [0]
    depth = 0
    for m in _TOKEN.finditer(text):
        tok = m.group()
        if len(tok) > 1 and tok[0] == "<":
            if tok.startswith("</"):
                depth = max(0, depth - 1)
            elif not tok.endswith("/>"):
                depth += 1
            if depth == 0:
                cuts.append(m.end())
        elif depth == 0:
            if len(tok) > 1 and tok[0] == "&":
                cuts.append(m.end())
            else:
                cuts.extend(range(m.start() + 1, m.end() + 1))
    return cuts


def _lines(text: str) -> list[str]:
    # перевод строки внутри элемента (<b>…\n…</b>) — не граница: разрез там сломал бы разметку
    safe = set(_cuts(text))
    lines: list[str] = []
    start = 0
    for i, ch in enumerate(text):
        if ch == "\n" and i in safe and i + 1 in safe:
            lines.append(text[start:i])
            start = i + 1
    lines.append(text[start:])
    return lines


def _plain_pieces(html_text: str, limit: int) -> list[str]:
    # безопасного разреза нет (один элемент длиннее лимита): кусок уходит без разметки,
    # экранированным текстом — Telegram покажет его как есть, и ничего не потеряется
    pieces: list[str] = []
    current: list[str] = []
    used = 0
    for ch in _plain_text(html_text):
        esc = escape(ch, quote=False)
        size = utf16_len(esc)
        if current and used + size > limit:
            pieces.append("".join(current))
            current, used = [], 0
        current.append(esc)
        used += size
    if current:
        pieces.append("".join(current))
    return pieces


def _cut_line(line: str, limit: int) -> list[str]:
    pieces: list[str] = []
    while utf16_len(line) > limit:
        units = list(itertools.accumulate((2 if ord(c) > 0xFFFF else 1 for c in line), initial=0))
        fit = [c for c in _cuts(line) if c > 0 and units[c] <= limit]
        if not fit:
            return [*pieces, *_plain_pieces(line, limit)]
        spaced = [c for c in fit if line[c - 1].isspace()]
        cut = (spaced or fit)[-1]
        pieces.append(line[:cut])
        line = line[cut:]
    return [*pieces, line]


def split_message(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Части не длиннее limit UTF-16 code unit, по границам строк и вне тегов/сущностей."""
    if utf16_len(text) <= limit:
        return [text]
    parts: list[str] = []
    current: str | None = None
    current_len = 0
    for line in _lines(text):
        for i, piece in enumerate(_cut_line(line, limit)):
            size = utf16_len(piece)
            # только первый кусок строки продолжает текущую часть через "\n", как в исходнике;
            # остальные куски той же строки — новые части, лишний перевод строки не появляется
            if i == 0 and current is not None and current_len + 1 + size <= limit:
                current = f"{current}\n{piece}"
                current_len += 1 + size
                continue
            if current is not None:
                parts.append(current)
            current, current_len = piece, size
    if current is not None:
        parts.append(current)
    # пустой текст Telegram не принимает; parts[:1] — если непустых частей нет вовсе
    return [p for p in parts if p.strip()] or parts[:1]


class TelegramQueue:
    def __init__(
        self,
        sender: Sender,
        chat_ids: Mapping[ChatKind, int | None],
        clock: Clock,
        *,
        max_per_min: int = 18,
        merge_backlog: int = 10,
    ) -> None:
        self._sender = sender
        self._chat_ids = dict(chat_ids)
        self._clock = clock
        self._merge_backlog = merge_backlog
        self._queues: dict[ChatKind, deque[OutgoingMessage]] = {k: deque() for k in ChatKind}
        # Ключевой параметр — chat id, а не kind: в shadow run все kinds указывают на admin chat и
        # должны разделять один лимит. Capacity 1 равномерно распределяет сообщения, без всплесков.
        self._buckets = {
            chat_id: TokenBucket(max_per_min / 60, 1, clock)
            for chat_id in set(self._chat_ids.values()) if chat_id is not None
        }
        self._blocked_until: dict[int, float] = {}
        self._backoff: dict[int, float] = {}
        self._last_error: dict[int, str] = {}
        self._overflow_noted_at: float | None = None
        self._dropped_callbacks: list[Callable[[], Awaitable[None]]] = []
        self._wakeup = asyncio.Event()
        self._log = structlog.get_logger().bind(component="telegram_queue")

    def put(self, msg: OutgoingMessage) -> None:
        if self._chat_ids.get(msg.kind) is None:
            self._log.warning("chat_not_configured_dropping", kind=msg.kind.value)
            return
        now = self._clock.monotonic()
        parts = split_message(msg.text)
        q = self._queues[msg.kind]
        for text in parts[:-1]:
            # кнопки и колбэки — только у последней части: её доставка означает, что дошло всё
            q.append(OutgoingMessage(msg.kind, text, mergeable=msg.mergeable, created_at=now,
                                     html=msg.html))
        q.append(replace(msg, text=parts[-1], created_at=now))
        self._trim(msg.kind)
        self._wakeup.set()

    def _trim(self, kind: ChatKind) -> None:
        q = self._queues[kind]
        if kind not in _CAPPED or len(q) <= _QUEUE_CAP:
            return
        dropped = 0
        while len(q) > _QUEUE_CAP:
            old = q.popleft()
            dropped += 1
            if old.on_dropped is not None:
                self._dropped_callbacks.append(old.on_dropped)  # put() синхронный: вызовем в drain
        self._log.warning("telegram_queue_overflow", kind=kind.value, dropped=dropped)
        if kind is ChatKind.EVENTS:
            mono = self._clock.monotonic()
            if (self._overflow_noted_at is None
                    or mono - self._overflow_noted_at >= _OVERFLOW_NOTE_EVERY_S):
                self._overflow_noted_at = mono
                self.put(OutgoingMessage(
                    ChatKind.ADMIN,
                    "⚠️ Telegram: очередь events переполнена, старые сообщения отброшены"))

    def _merge_events(self) -> None:
        q = self._queues[ChatKind.EVENTS]
        if len(q) <= self._merge_backlog or not any(m.mergeable for m in q):
            return
        mergeable = [m for m in q if m.mergeable]
        rest = [m for m in q if not m.mergeable]
        q.clear()
        chunk: list[OutgoingMessage] = []
        size = 0
        for m in mergeable:
            n = utf16_len(m.text)
            if chunk and size + 2 + n > _MERGE_CHUNK:
                q.append(_merged(chunk))
                chunk, size = [], 0
            size += n + (2 if chunk else 0)
            chunk.append(m)
        if chunk:
            q.append(_merged(chunk))
        q.extend(rest)

    async def _run_dropped_callbacks(self) -> None:
        callbacks, self._dropped_callbacks = self._dropped_callbacks, []
        for callback in callbacks:
            try:
                await callback()
            except Exception:
                self._log.exception("telegram_on_dropped_failed")

    async def _drop(
        self, msg: OutgoingMessage, reason: str, mono: float, detail: str | None = None
    ) -> None:
        # detail — ответ Telegram («chat not found», «bot was kicked»): по одному типу ошибки
        # не понять, что чинить
        self._log.warning("telegram_dropped", kind=msg.kind.value, reason=reason,
                          age_s=round(mono - msg.created_at, 1), error=detail)
        if msg.on_dropped is not None:
            try:
                await msg.on_dropped()
            except Exception:
                self._log.exception("telegram_on_dropped_failed", kind=msg.kind.value)
        if msg.kind is not ChatKind.ADMIN:
            why = f"{reason}: {detail}" if detail else reason
            self.put(OutgoingMessage(
                ChatKind.ADMIN,
                f"⚠️ Telegram: не доставлено сообщение ({msg.kind.value}): {escape(why[:300])}"))

    async def _expire(self, kind: ChatKind, chat_id: int, mono: float) -> None:
        q = self._queues[kind]
        ttl = _TTL_S[kind]
        if not any(mono - m.created_at > ttl for m in q):
            return
        expired = [m for m in q if mono - m.created_at > ttl]
        kept = [m for m in q if mono - m.created_at <= ttl]
        q.clear()
        q.extend(kept)
        # у сообщений за упавшим первым причина одна — ошибка, которая держит этот чат
        reason = self._last_error.get(chat_id, "TTL")
        for m in expired:
            await self._drop(m, reason, mono)

    async def drain_once(self) -> float | None:
        await self._run_dropped_callbacks()
        self._merge_events()
        waits: list[float] = []
        mono = self._clock.monotonic()
        for kind in _PRIORITY:
            q = self._queues[kind]
            if not q:
                continue
            chat_id = self._chat_ids[kind]
            assert chat_id is not None  # put() отбрасывает сообщения для неконфигурированных чатов
            await self._expire(kind, chat_id, mono)
            if not q:
                continue
            blocked = self._blocked_until.get(chat_id, 0.0) - mono
            if blocked > 0:
                waits.append(blocked)
                continue
            bucket = self._buckets[chat_id]
            if not bucket.try_acquire():
                waits.append(bucket.delay_until_available())
                continue
            await self._send(kind, chat_id, q.popleft(), mono)
            return 0.0
        return min(waits) if waits else None

    async def _send(self, kind: ChatKind, chat_id: int, msg: OutgoingMessage, mono: float) -> None:
        q = self._queues[kind]
        try:
            message_id = await self._sender.send(chat_id, msg.text, msg.keyboard, html=msg.html)
        except RetryAfterError as exc:
            q.appendleft(msg)
            self._blocked_until[chat_id] = mono + exc.seconds
            self._last_error[chat_id] = type(exc).__name__
            self._log.warning("telegram_retry_after", kind=kind.value, chat_id=chat_id,
                              retry_after_s=exc.seconds)
            return
        except PermanentSendError as exc:
            if msg.html and _PARSE_ERROR in str(exc):
                # битая разметка — не повод терять сообщение: один раз тот же текст без HTML
                self._log.warning("telegram_plain_fallback", kind=kind.value, chat_id=chat_id)
                q.appendleft(replace(msg, text=_plain_text(msg.text), html=False, mergeable=False))
                return
            # тип исходной ошибки aiogram (Forbidden, NotFound…) объясняет админу больше обёртки
            cause = exc.__cause__ or exc
            await self._drop(msg, type(cause).__name__, mono, detail=redact(str(cause)))
            return
        except Exception as exc:
            # сбой сети или 5xx: сообщение остаётся первым, чат ждёт всё дольше — до TTL
            delay = self._backoff.get(chat_id, _BACKOFF_FIRST_S)
            self._blocked_until[chat_id] = mono + delay
            self._backoff[chat_id] = min(delay * 2, _BACKOFF_MAX_S)
            self._last_error[chat_id] = type(exc).__name__
            q.appendleft(msg)
            self._log.exception("telegram_send_failed", kind=kind.value, chat_id=chat_id,
                                retry_in_s=delay)
            return
        self._backoff.pop(chat_id, None)
        self._last_error.pop(chat_id, None)
        if msg.on_sent is not None:
            try:
                await msg.on_sent(message_id)
            except Exception:
                self._log.exception("telegram_on_sent_failed", kind=kind.value, chat_id=chat_id,
                                    message_id=message_id)

    async def flush(self, timeout_s: float) -> None:
        """Остановка сервиса: одна попытка на сообщение, без лимитов и backoff, до timeout_s."""
        self._merge_events()

        async def send_all() -> None:
            mono = self._clock.monotonic()
            for kind in _PRIORITY:
                chat_id = self._chat_ids[kind]
                q = self._queues[kind]
                while q and chat_id is not None:
                    msg = q.popleft()
                    if mono - msg.created_at > _TTL_S[kind]:
                        continue  # устаревший алерт при остановке уже только вводит в заблуждение
                    try:
                        message_id = await self._sender.send(chat_id, msg.text, msg.keyboard,
                                                             html=msg.html)
                    except Exception as exc:
                        self._log.warning("telegram_flush_failed", kind=kind.value,
                                          error=type(exc).__name__)
                        continue
                    if msg.on_sent is not None:
                        try:
                            await msg.on_sent(message_id)
                        except Exception:
                            self._log.exception("telegram_on_sent_failed", kind=kind.value,
                                                chat_id=chat_id, message_id=message_id)

        try:
            await asyncio.wait_for(send_all(), timeout_s)
        except TimeoutError:
            self._log.warning("telegram_flush_timeout",
                              left=sum(len(q) for q in self._queues.values()))

    async def run(self) -> None:
        while True:
            self._wakeup.clear()
            wait = await self.drain_once()
            if wait is None:
                await self._wakeup.wait()
            elif wait > 0:
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=wait)
                except TimeoutError:
                    pass


def _merged(chunk: list[OutgoingMessage]) -> OutgoingMessage:
    # склейка не омолаживает события: возраст — от самого старого, иначе хвост пережил бы TTL
    return OutgoingMessage(ChatKind.EVENTS, "\n\n".join(m.text for m in chunk),
                           created_at=min(m.created_at for m in chunk))

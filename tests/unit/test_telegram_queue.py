from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
import structlog.testing

from arbmon.alerts.queue import (
    ChatKind,
    OutgoingMessage,
    PermanentSendError,
    RetryAfterError,
    TelegramQueue,
    split_message,
    utf16_len,
)
from arbmon.core.clock import FakeClock

CHATS = {ChatKind.ALERTS: 1, ChatKind.EVENTS: 2, ChatKind.ADMIN: 3}


class FakeSender:
    def __init__(self, fail_with: list[Exception] | None = None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.html: list[bool] = []
        self.keyboards: list[Any | None] = []
        self.attempts = 0
        self._fail = list(fail_with or [])

    async def send(self, chat_id: int, text: str, keyboard: Any | None, *, html: bool = True) -> int:
        self.attempts += 1
        if self._fail:
            raise self._fail.pop(0)
        self.sent.append((chat_id, text))
        self.html.append(html)
        self.keyboards.append(keyboard)
        return len(self.sent)


class DownChatSender(FakeSender):
    """Чаты из down недоступны (сеть), пока монотонные часы не дойдут до up_at."""

    def __init__(self, clock: FakeClock, down: set[int], up_at: float = float("inf")) -> None:
        super().__init__()
        self._clock = clock
        self._down = down
        self._up_at = up_at

    async def send(self, chat_id: int, text: str, keyboard: Any | None, *, html: bool = True) -> int:
        if chat_id in self._down and self._clock.monotonic() < self._up_at:
            self.attempts += 1
            raise ConnectionError("telegram unreachable")
        return await super().send(chat_id, text, keyboard, html=html)


async def run_for(q: TelegramQueue, clock: FakeClock, seconds: float) -> None:
    """Крутит очередь, как run(): часы двигаются ровно на ожидание, которое просит drain_once."""
    end = clock.monotonic() + seconds
    for _ in range(100_000):
        wait = await q.drain_once()
        if wait is None or clock.monotonic() >= end:
            return
        if wait > 0:
            clock.advance(min(wait, end - clock.monotonic()))
    raise AssertionError("очередь не успокоилась")


def texts(sender: FakeSender, chat_id: int) -> list[str]:
    return [t for c, t in sender.sent if c == chat_id]


async def test_alerts_have_priority_over_admin() -> None:
    sender = FakeSender()
    q = TelegramQueue(sender, CHATS, FakeClock())
    q.put(OutgoingMessage(ChatKind.ADMIN, "admin"))
    q.put(OutgoingMessage(ChatKind.ALERTS, "alert"))
    await q.drain_once()
    assert sender.sent == [(1, "alert")]


async def test_per_chat_rate_limit() -> None:
    clock = FakeClock()
    sender = FakeSender()
    q = TelegramQueue(sender, CHATS, clock, max_per_min=18)
    q.put(OutgoingMessage(ChatKind.ALERTS, "a1"))
    q.put(OutgoingMessage(ChatKind.ALERTS, "a2"))
    assert await q.drain_once() == 0.0
    wait = await q.drain_once()
    assert wait == pytest.approx(60 / 18)
    clock.advance(60 / 18)
    await q.drain_once()
    assert [t for _, t in sender.sent] == ["a1", "a2"]


async def test_kinds_sharing_one_chat_share_its_limit() -> None:
    clock = FakeClock()
    sender = FakeSender()
    shared = {ChatKind.ALERTS: 3, ChatKind.EVENTS: 3, ChatKind.ADMIN: 3}  # настройка shadow run
    q = TelegramQueue(sender, shared, clock, max_per_min=18)
    q.put(OutgoingMessage(ChatKind.ALERTS, "alert"))
    q.put(OutgoingMessage(ChatKind.ADMIN, "admin"))
    await q.drain_once()
    assert await q.drain_once() == pytest.approx(60 / 18)
    assert sender.sent == [(3, "alert")]


async def test_retry_after_blocks_chat_and_requeues() -> None:
    clock = FakeClock()
    sender = FakeSender(fail_with=[RetryAfterError(7)])
    q = TelegramQueue(sender, CHATS, clock)
    q.put(OutgoingMessage(ChatKind.ALERTS, "a1"))
    await q.drain_once()
    assert sender.sent == []
    assert await q.drain_once() == pytest.approx(7)
    clock.advance(7)
    await q.drain_once()
    assert sender.sent == [(1, "a1")]


async def test_event_backlog_is_merged() -> None:
    sender = FakeSender()
    q = TelegramQueue(sender, CHATS, FakeClock(), merge_backlog=10)
    for i in range(12):
        q.put(OutgoingMessage(ChatKind.EVENTS, f"e{i}", mergeable=True))
    await q.drain_once()
    assert len(sender.sent) == 1
    assert sender.sent[0][1].startswith("e0\n\ne1")
    assert await q.drain_once() is None


async def test_merged_events_keep_their_age() -> None:
    # склейка не должна омолаживать события: иначе старый хвост жил бы дольше своего TTL
    clock = FakeClock()
    sender = DownChatSender(clock, down={2})
    q = TelegramQueue(sender, CHATS, clock, merge_backlog=10)
    for i in range(12):
        q.put(OutgoingMessage(ChatKind.EVENTS, f"e{i}", mergeable=True))
    await run_for(q, clock, 3700)
    assert texts(sender, 2) == []
    assert texts(sender, 3) == ["⚠️ Telegram: не доставлено сообщение (events): ConnectionError"]


async def test_on_sent_receives_message_id_and_unconfigured_chat_is_dropped() -> None:
    sender = FakeSender()
    q = TelegramQueue(sender, {ChatKind.ALERTS: 1, ChatKind.EVENTS: None, ChatKind.ADMIN: 3},
                      FakeClock())
    got: list[int] = []

    async def on_sent(message_id: int) -> None:
        got.append(message_id)

    q.put(OutgoingMessage(ChatKind.EVENTS, "dropped"))
    q.put(OutgoingMessage(ChatKind.ALERTS, "kept", on_sent=on_sent))
    await q.drain_once()
    assert got == [1]
    assert await q.drain_once() is None


async def test_transient_failure_backs_off_exponentially_and_keeps_the_message() -> None:
    # временный сбой не выбрасывает сообщение: оно ждёт первым, пауза растёт 5 → 60 с
    clock = FakeClock()
    sender = FakeSender(fail_with=[RuntimeError("x")] * 6)
    q = TelegramQueue(sender, CHATS, clock)
    q.put(OutgoingMessage(ChatKind.ADMIN, "flaky"))
    pauses = []
    for _ in range(6):
        assert await q.drain_once() == 0.0  # попытка не удалась
        wait = await q.drain_once()
        assert wait is not None
        pauses.append(wait)
        clock.advance(wait)
    assert pauses == [5, 10, 20, 40, 60, 60]
    await q.drain_once()
    assert sender.sent == [(3, "flaky")]  # шестая пауза прошла — доставлено, а не выброшено

    sender._fail = [RuntimeError("y")]
    q.put(OutgoingMessage(ChatKind.ADMIN, "next"))
    clock.advance(60)
    await q.drain_once()
    assert await q.drain_once() == 5  # после успешной отправки backoff снова с 5 с


async def test_transient_outage_of_60s_delivers_alert_once() -> None:
    clock = FakeClock()
    sender = DownChatSender(clock, down={1}, up_at=60)
    q = TelegramQueue(sender, CHATS, clock)
    dropped: list[int] = []

    async def on_dropped() -> None:
        dropped.append(1)

    q.put(OutgoingMessage(ChatKind.ALERTS, "alert", on_dropped=on_dropped))
    await run_for(q, clock, 600)
    assert sender.sent == [(1, "alert")]  # ни дублей, ни уведомления админу
    assert sender.attempts == 5  # попытки на 0, 5, 15, 35 и 75 с
    assert dropped == []


async def test_permanent_error_drops_once_with_admin_notice_and_callback() -> None:
    clock = FakeClock()
    sender = FakeSender(fail_with=[PermanentSendError("Forbidden: bot was kicked from the group chat")])
    q = TelegramQueue(sender, CHATS, clock)
    dropped: list[int] = []

    async def on_dropped() -> None:
        dropped.append(1)

    q.put(OutgoingMessage(ChatKind.ALERTS, "alert", on_dropped=on_dropped))
    await run_for(q, clock, 600)
    assert dropped == [1]
    assert sender.attempts == 2  # одна попытка алерта (без повторов) и уведомление админу
    assert sender.sent == [(3, "⚠️ Telegram: не доставлено сообщение (alerts): PermanentSendError: "
                               "Forbidden: bot was kicked from the group chat")]


async def test_drop_log_carries_telegram_description() -> None:
    # по одному типу ошибки не понять, что не так: «chat not found» и «bot was kicked» лечатся по-разному
    clock = FakeClock()
    sender = FakeSender(fail_with=[PermanentSendError("Bad Request: chat not found <b>")])
    q = TelegramQueue(sender, CHATS, clock)
    with structlog.testing.capture_logs() as logs:
        q.put(OutgoingMessage(ChatKind.ADMIN, "heartbeat"))
        await run_for(q, clock, 10)
    dropped = [e for e in logs if e["event"] == "telegram_dropped"]
    assert len(dropped) == 1 and "chat not found" in dropped[0]["error"]


async def test_alert_older_than_ttl_is_dropped_with_notice() -> None:
    clock = FakeClock()
    sender = DownChatSender(clock, down={1})
    q = TelegramQueue(sender, CHATS, clock)
    dropped: list[int] = []

    async def on_dropped() -> None:
        dropped.append(1)

    q.put(OutgoingMessage(ChatKind.ALERTS, "alert", on_dropped=on_dropped))
    await run_for(q, clock, 599)
    assert dropped == [] and texts(sender, 3) == []  # моложе 10 минут — ещё пытаемся
    await run_for(q, clock, 120)
    assert dropped == [1]
    assert texts(sender, 3) == ["⚠️ Telegram: не доставлено сообщение (alerts): ConnectionError"]
    assert texts(sender, 1) == []


async def test_expired_admin_message_is_dropped_without_a_notice_about_itself() -> None:
    clock = FakeClock()
    sender = DownChatSender(clock, down={3})
    q = TelegramQueue(sender, CHATS, clock)
    q.put(OutgoingMessage(ChatKind.ADMIN, "admin"))
    await run_for(q, clock, 3700)
    assert await q.drain_once() is None  # выброшено, и новых сообщений о себе не породило
    assert sender.sent == []


async def test_unparsable_html_is_resent_once_as_plain_text() -> None:
    clock = FakeClock()
    parse_error = PermanentSendError("Bad Request: can't parse entities: Unsupported start tag \"x\"")
    sender = FakeSender(fail_with=[parse_error])
    q = TelegramQueue(sender, CHATS, clock)
    got: list[int] = []

    async def on_sent(message_id: int) -> None:
        got.append(message_id)

    q.put(OutgoingMessage(ChatKind.ALERTS, "<b>ONE</b> &amp; <x> 5 &lt; 7", on_sent=on_sent))
    await run_for(q, clock, 60)
    assert sender.sent == [(1, "ONE &  5 < 7")] and sender.html == [False]
    assert got == [1]


async def test_plain_resend_that_fails_permanently_is_dropped() -> None:
    clock = FakeClock()
    sender = FakeSender(fail_with=[
        PermanentSendError("Bad Request: can't parse entities: Unsupported start tag \"x\""),
        PermanentSendError("Bad Request: message is too long"),
    ])
    q = TelegramQueue(sender, CHATS, clock)
    q.put(OutgoingMessage(ChatKind.EVENTS, "<x>boom"))
    await run_for(q, clock, 60)
    assert sender.sent == [(3, "⚠️ Telegram: не доставлено сообщение (events): PermanentSendError: "
                               "Bad Request: message is too long")]


def test_split_message_9000_chars_into_three_parts_on_newlines() -> None:
    lines = ["x" * 99] * 89 + ["y" * 100]
    text = "\n".join(lines)
    assert len(text) == 9000
    parts = split_message(text)
    assert len(parts) == 3
    assert all(utf16_len(p) <= 4000 for p in parts)
    assert "\n".join(parts) == text  # режем только по переводам строк


def test_split_counts_utf16_units_not_code_points() -> None:
    # 🔄 вне BMP — два code unit: 100 строк по 30 эмодзи это 6000 единиц, но лишь 3000 символов
    text = "\n".join(["🔄" * 30] * 100)
    parts = split_message(text)
    assert len(parts) == 2
    assert all(utf16_len(p) <= 4000 for p in parts)
    assert "\n".join(parts) == text


def test_split_long_line_only_outside_tags_and_entities() -> None:
    line = " ".join(['<a href="https://x.io/?a=1&amp;b=2">ONE</a> <b>&lt;7</b> 🔄'] * 300)
    parts = split_message(line)
    assert len(parts) > 1
    assert "".join(parts) == line  # внутри строки кусок не теряется и лишних переводов нет
    for p in parts:
        assert utf16_len(p) <= 4000
        assert p.count("<b>") == p.count("</b>") and p.count("<a ") == p.count("</a>")
        assert re.search(r"&[#\w]*$", p) is None  # не оборвана сущность
        assert re.search(r"<[^>]*$", p) is None  # не оборван тег


def test_split_line_that_cannot_be_cut_outside_a_tag_goes_as_escaped_plain_text() -> None:
    line = '<a href="https://x.io">' + "y" * 5000 + " &lt;z&gt;</a>"
    parts = split_message(line)
    assert all(utf16_len(p) <= 4000 and "<a" not in p for p in parts)
    assert "".join(parts) == "y" * 5000 + " &lt;z&gt;"  # без разметки, текст экранирован


async def test_long_text_is_queued_as_parts_with_keyboard_and_callbacks_on_the_last() -> None:
    clock = FakeClock()
    sender = FakeSender()
    q = TelegramQueue(sender, CHATS, clock, max_per_min=6000)
    got: list[int] = []

    async def on_sent(message_id: int) -> None:
        got.append(message_id)

    text = "\n".join(["x" * 99] * 89 + ["y" * 100])
    q.put(OutgoingMessage(ChatKind.ALERTS, text, keyboard="kb", on_sent=on_sent))
    await run_for(q, clock, 60)
    assert [t for _, t in sender.sent] == split_message(text)
    assert sender.keyboards == [None, None, "kb"]
    assert got == [3]  # on_sent — после последней части


async def test_events_and_admin_are_capped_alerts_are_not() -> None:
    clock = FakeClock()
    sender = FakeSender()
    q = TelegramQueue(sender, CHATS, clock, max_per_min=6000)
    for i in range(520):
        q.put(OutgoingMessage(ChatKind.ADMIN, f"m{i}"))
    for i in range(600):
        q.put(OutgoingMessage(ChatKind.ALERTS, f"a{i}"))
    for i in range(1100):  # две волны переполнения за один час — одна заметка админу
        q.put(OutgoingMessage(ChatKind.EVENTS, f"e{i}"))
    await run_for(q, clock, 3600)
    assert texts(sender, 1) == [f"a{i}" for i in range(600)]
    assert texts(sender, 2) == [f"e{i}" for i in range(600, 1100)]
    admin = texts(sender, 3)
    assert len(admin) == 500  # сама заметка тоже в очереди admin и вытеснила старое
    assert admin[-1] == "⚠️ Telegram: очередь events переполнена, старые сообщения отброшены"
    assert admin[0] == "m21"


async def test_on_sent_exception_is_logged_and_does_not_requeue() -> None:
    sender = FakeSender()
    clock = FakeClock()
    q = TelegramQueue(sender, CHATS, clock)
    called = []

    async def failing_callback(message_id: int) -> None:
        called.append(message_id)
        raise RuntimeError("callback_failed")

    q.put(OutgoingMessage(ChatKind.ALERTS, "alert1", on_sent=failing_callback))
    assert await q.drain_once() == 0.0
    assert called == [1]
    assert sender.sent == [(1, "alert1")]
    q.put(OutgoingMessage(ChatKind.ALERTS, "alert2"))
    clock.advance(60 / 18)
    assert await q.drain_once() == 0.0
    assert sender.sent == [(1, "alert1"), (1, "alert2")]


async def test_flush_sends_pending_once_without_limits_and_stops_at_timeout() -> None:
    clock = FakeClock()
    sender = FakeSender(fail_with=[ConnectionError("down")])
    q = TelegramQueue(sender, CHATS, clock)
    q.put(OutgoingMessage(ChatKind.ADMIN, "admin"))
    q.put(OutgoingMessage(ChatKind.ALERTS, "a1"))
    q.put(OutgoingMessage(ChatKind.ALERTS, "a2"))
    await q.flush(5.0)
    # a1 не дошёл и не повторяется; лимит 18/мин на остановке не ждём
    assert sender.sent == [(1, "a2"), (3, "admin")]
    assert await q.drain_once() is None

    class SlowSender(FakeSender):
        async def send(self, chat_id: int, text: str, keyboard: Any | None, *,
                       html: bool = True) -> int:
            await asyncio.sleep(10)
            return 1

    slow = TelegramQueue(SlowSender(), CHATS, clock)
    slow.put(OutgoingMessage(ChatKind.ALERTS, "stuck"))
    await asyncio.wait_for(slow.flush(0.05), timeout=2)  # не дольше отведённого времени

from __future__ import annotations

from arbmon.alerts.handlers import handle_callback, handle_command


class FakeServices:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    async def recheck(self, alert_id: int) -> str:
        self.calls.append(("recheck", (alert_id,)))
        return "ok"

    async def mute_alert(self, alert_id: int, hours: int) -> str:
        self.calls.append(("mute_alert", (alert_id, hours)))
        return "muted"

    async def feedback(self, alert_id: int, ok: bool) -> str:
        self.calls.append(("feedback", (alert_id, ok)))
        return "thanks"

    async def status(self) -> str:
        return "status"

    async def check(self, arg: str) -> str:
        self.calls.append(("check", (arg,)))
        return "report"

    async def mute_symbol(self, symbol: str, hours: int) -> str:
        self.calls.append(("mute_symbol", (symbol, hours)))
        return "muted"

    async def digest(self) -> str:
        return "digest"


async def test_callbacks_dispatch_and_access_control() -> None:
    s = FakeServices()
    assert await handle_callback(s, {1}, 2, "rc:5") == "⛔ нет доступа"
    assert await handle_callback(s, {1}, 1, "rc:5") == "ok"
    assert await handle_callback(s, {1}, 1, "mu:5:24") == "muted"
    assert await handle_callback(s, {1}, 1, "fb:5:1") == "thanks"
    assert s.calls == [("recheck", (5,)), ("mute_alert", (5, 24)), ("feedback", (5, True))]


async def test_commands() -> None:
    s = FakeServices()
    assert await handle_command(s, {1}, 1, "check", "ONE") == "report"
    assert await handle_command(s, {1}, 1, "mute", "one 6") == "muted"
    assert ("mute_symbol", ("ONE", 6)) in s.calls
    assert "использование" in (await handle_command(s, {1}, 1, "mute", "one") or "")
    assert await handle_command(s, {1}, 9, "status", None) is None  # посторонних игнорируем


def test_truncate_popup_stays_within_utf16_limit() -> None:
    from arbmon.alerts.handlers import _truncate_popup

    # эмодзи вне BMP занимают по два code unit в UTF-16 — символьная длина Python тут не годится
    trimmed = _truncate_popup("🔄" * 150)
    assert len(trimmed.encode("utf-16-le")) // 2 <= 200


async def test_long_replies_are_sent_as_several_messages() -> None:
    from arbmon.alerts.handlers import answer_in_parts

    sent: list[str] = []

    async def answer(text: str) -> None:
        sent.append(text)

    long_text = "\n".join(["binance: ONE/USDT · сети: ETH→ethereum (деп OPEN, выв OPEN)"] * 200)
    await answer_in_parts(answer, long_text)
    assert len(sent) == 4
    assert "\n".join(sent) == long_text
    assert all(len(p.encode("utf-16-le")) // 2 <= 4000 for p in sent)


async def test_router_answers_a_long_command_reply_in_parts() -> None:
    from types import SimpleNamespace

    from aiogram.filters import CommandObject

    from arbmon.alerts.handlers import build_router

    class LongStatus(FakeServices):
        async def status(self) -> str:
            return "\n".join([f"строка {i} " + "x" * 90 for i in range(100)])

    router = build_router(LongStatus(), {1})
    on_command = router.message.handlers[0].callback
    sent: list[str] = []

    async def answer(text: str) -> None:
        sent.append(text)

    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=answer)
    await on_command(message, CommandObject(command="status"))
    assert len(sent) == 3 and all(len(p) <= 4000 for p in sent)


# --- /check и 🔄 дорогие (стаканы бирж): cooldown на пользователя и одна проверка за раз ---


async def test_check_and_recheck_have_a_per_user_per_command_cooldown() -> None:
    from arbmon.alerts.handlers import CheckGate

    now = [0.0]
    gate = CheckGate(clock=lambda: now[0])
    s = FakeServices()
    assert await handle_command(s, {1, 2}, 1, "check", "ONE", gate) == "report"
    assert await handle_command(s, {1, 2}, 1, "check", "ONE", gate) == "⏳ занят, повтори через 10 с"
    now[0] = 4.5
    assert await handle_command(s, {1, 2}, 1, "check", "ONE", gate) == "⏳ занят, повтори через 6 с"
    assert await handle_callback(s, {1, 2}, 1, "rc:5", gate) == "ok"  # другая команда
    assert await handle_command(s, {1, 2}, 2, "check", "ONE", gate) == "report"  # другой пользователь
    now[0] = 10.0
    assert await handle_command(s, {1, 2}, 1, "check", "ONE", gate) == "report"
    assert [c for c in s.calls if c[0] == "check"] == [("check", ("ONE",))] * 3
    assert await handle_command(s, {1, 2}, 1, "check", None, gate) == "использование: /check ONE"


async def test_only_one_check_or_recheck_runs_at_a_time() -> None:
    import asyncio

    from arbmon.alerts.handlers import CheckGate

    gate = CheckGate(clock=lambda: 0.0)
    release = asyncio.Event()

    class Slow(FakeServices):
        async def check(self, arg: str) -> str:
            await release.wait()
            return "report"

    s = Slow()
    first = asyncio.create_task(handle_command(s, {1, 2}, 1, "check", "ONE", gate))
    await asyncio.sleep(0)  # первая проверка заняла замок
    assert await handle_callback(s, {1, 2}, 2, "rc:5", gate) == "⏳ занят, повтори через 10 с"
    release.set()
    assert await first == "report"
    assert await handle_callback(s, {1, 2}, 2, "rc:5", gate) == "ok"  # отказ не запускал cooldown


async def test_router_throttles_repeated_check_commands() -> None:
    from types import SimpleNamespace

    from aiogram.filters import CommandObject

    from arbmon.alerts.handlers import build_router

    on_command = build_router(FakeServices(), {1}).message.handlers[0].callback
    sent: list[str] = []

    async def answer(text: str) -> None:
        sent.append(text)

    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=answer)
    await on_command(message, CommandObject(command="check", args="ONE"))
    await on_command(message, CommandObject(command="check", args="ONE"))
    assert sent[0] == "report" and sent[1].startswith("⏳ занят, повтори через")

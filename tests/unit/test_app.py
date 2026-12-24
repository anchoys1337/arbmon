from __future__ import annotations

from pathlib import Path

import pytest

from arbmon.alerts.queue import ChatKind, OutgoingMessage
from arbmon.app import App, heartbeat_text
from arbmon.config import AppConfig, Secrets
from arbmon.core.clock import Clock
from arbmon.core.clock import FakeClock as CoreFakeClock


class FakeClock(Clock):
    def __init__(self, now: float = 0.0) -> None:
        self._now = now

    def now(self) -> float:
        return self._now


async def test_app_create_closes_db_on_migration_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    close_called = False

    class FakeDb:
        async def close(self) -> None:
            nonlocal close_called
            close_called = True

    async def fake_connect(_path):  # type: ignore
        return FakeDb()

    async def fake_migrate(_db):  # type: ignore
        raise RuntimeError("migration failed")

    monkeypatch.setattr("arbmon.app.connect", fake_connect)
    monkeypatch.setattr("arbmon.app.migrate", fake_migrate)

    config = AppConfig(exchanges=[], chains=[])
    secrets = Secrets(_env_file=None)
    clock = FakeClock()

    with pytest.raises(RuntimeError, match="migration failed"):
        await App.create(config, secrets, clock)

    assert close_called


async def test_without_token_messages_go_to_the_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # локальный запуск без Telegram: сообщения должны печататься, а не выбрасываться как «чат не настроен»
    secrets = Secrets(_env_file=None, db_path=tmp_path / "a.sqlite3")
    app = await App.create(AppConfig(exchanges=[], chains=[]), secrets, CoreFakeClock())
    try:
        for kind in ChatKind:
            app.queue.put(OutgoingMessage(kind, f"проверка {kind.value}"))
            await app.queue.drain_once()
    finally:
        await app.close()
    out = capsys.readouterr().out
    assert "chat_not_configured_dropping" not in out
    for kind in ChatKind:
        assert f"проверка {kind.value}" in out


def test_heartbeat_text_handles_clock_skew() -> None:
    assert heartbeat_text(1000.0, 900.0) == "💓 arbmon alive · uptime 0h00m"


async def test_smoke_exchange_handles_factory_failure() -> None:
    from arbmon.ops.smoke import smoke_exchange

    def bad_factory(exchange_id: str, _creds):  # type: ignore
        raise ValueError("unknown exchange")

    res = await smoke_exchange("unknown", {}, exchange_factory=bad_factory)
    assert not res.public_ok
    assert "ValueError" in res.public_error
    assert res.currencies_ok is None


def test_error_redaction() -> None:
    # redact_error общий для CLI, check, smoke и pipeline: подписанный URL не должен попасть в текст
    from arbmon.logs import redact_error

    exc = RuntimeError(
        "binance GET https://api.binance.com/sapi/v1/capital/config/getall?timestamp=1&signature=deadbeef"
    )
    error_text = redact_error(exc)
    assert "?<redacted>" in error_text
    assert "deadbeef" not in error_text
    assert "signature=" not in error_text


async def test_close_flushes_telegram_queue_before_closing_db_and_bot() -> None:
    from types import SimpleNamespace

    calls: list[str] = []

    class Queue:
        async def flush(self, timeout_s: float) -> None:
            calls.append(f"flush {timeout_s:g}")

    class Closable:
        def __init__(self, name: str) -> None:
            self._name = name

        async def close(self) -> None:
            calls.append(self._name)

    bot = SimpleNamespace(session=Closable("bot"))
    app = App(AppConfig(exchanges=[], chains=[]), Secrets(_env_file=None), FakeClock(),
              Closable("db"), Queue(), None, bot)  # type: ignore[arg-type]
    await app.close()
    assert calls == ["flush 5", "db", "bot"]

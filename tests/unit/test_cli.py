from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import ClassVar

import pytest

from arbmon import cli
from arbmon.app import heartbeat_text
from arbmon.cli import build_parser
from tests.helpers import REPO


def test_parser_subcommands() -> None:
    p = build_parser()
    assert p.parse_args(["run"]).command == "run"
    args = p.parse_args(["record-once", "gate", "--out", "x"])
    assert (args.command, args.exchange, args.out) == ("record-once", "gate", "x")
    assert p.parse_args(["smoke-regions"]).command == "smoke-regions"
    assert p.parse_args(["check", "ONE"]).symbol == "ONE"
    assert p.parse_args(["replay", "data/recordings"]).path == "data/recordings"


def test_heartbeat_text_shows_uptime() -> None:
    assert heartbeat_text(1000.0, 1000.0 + 3 * 3600 + 5 * 60) == "💓 arbmon alive · uptime 3h05m"


async def test_run_always_cleans_up_when_pipeline_construction_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # try должен начинаться до App.create, а finally — закрывать всё построенное,
    # даже если Pipeline(...) упал раньше pipeline.start(); никакой реальной сети/ключей не нужно.
    class FakeApp:
        def __init__(self) -> None:
            self.db = self.queue = self.sink = object()
            self.closed = False
            created.append(self)

        @classmethod
        async def create(cls, config: object, secrets: object, clock: object) -> FakeApp:
            return cls()

        async def close(self) -> None:
            self.closed = True

    created: list[FakeApp] = []

    class FakeSecrets:
        tg_allowed_user_ids: ClassVar[list[int]] = []

        def exchange_credentials(self, exchange_id: str) -> dict[str, str]:
            return {}  # без ключей и без .env — никаких реальных учётных данных

    def raising_pipeline(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "App", FakeApp)
    monkeypatch.setattr(cli, "Secrets", FakeSecrets)
    monkeypatch.setattr(cli, "Pipeline", raising_pipeline)

    with pytest.raises(RuntimeError, match="boom"):
        await cli._run(REPO / "config" / "config.yaml")

    assert created and created[0].closed  # app.close() дождались, зависания не случилось


# --- ключи бирж обязаны быть только для чтения: проверка перед стартом ---


class RunQueue:
    def __init__(self) -> None:
        self.messages: list[object] = []

    def put(self, msg: object) -> None:
        self.messages.append(msg)


class RunBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, **kwargs: object) -> object:
        from types import SimpleNamespace

        self.sent.append((kwargs["chat_id"], kwargs["text"]))  # type: ignore[arg-type]
        return SimpleNamespace(message_id=1)


def install_run_fakes(monkeypatch: pytest.MonkeyPatch, responses: dict[str, object],
                      bot: RunBot | None) -> tuple[list[object], list[object], dict[str, object]]:
    from tests.unit.test_keycheck import KeyedExchange

    apps: list[object] = []
    pipelines: list[object] = []
    exchanges: dict[str, object] = {}

    class RunApp:
        def __init__(self) -> None:
            self.db = self.sink = object()
            self.queue = RunQueue()
            self.bot = bot
            self.ran = self.closed = False
            apps.append(self)

        @classmethod
        async def create(cls, config: object, secrets: object, clock: object) -> RunApp:
            return cls()

        def add_task(self, name: str, factory: object) -> None:
            pass

        async def run(self) -> None:
            self.ran = True

        async def close(self) -> None:
            self.closed = True

    class RunPipeline:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.started = False
            pipelines.append(self)

        async def start(self) -> None:
            self.started = True

        async def warm_up(self) -> None:
            pass

        def install(self, add_task: object) -> None:
            pass

        async def close(self) -> None:
            pass

    class RunSecrets:
        tg_allowed_user_ids: ClassVar[list[int]] = []
        tg_admin_chat = 99

        def exchange_credentials(self, exchange_id: str) -> dict[str, str]:
            # фиктивные значения: реальные ключи и .env тестам не нужны
            return {"apiKey": "k", "secret": "s"} if exchange_id in responses else {}

    def fake_make_exchange(exchange_id: str, creds: object) -> object:
        exchanges[exchange_id] = KeyedExchange(exchange_id, responses.get(exchange_id))
        return exchanges[exchange_id]

    monkeypatch.setattr(cli, "App", RunApp)
    monkeypatch.setattr(cli, "Pipeline", RunPipeline)
    monkeypatch.setattr(cli, "Secrets", RunSecrets)
    monkeypatch.setattr(cli, "make_exchange", fake_make_exchange)
    return apps, pipelines, exchanges


async def test_run_refuses_to_start_with_a_key_that_can_withdraw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import structlog

    from tests.unit.test_keycheck import BINANCE_READ_ONLY

    bot = RunBot()
    apps, pipelines, exchanges = install_run_fakes(
        monkeypatch, {"binance": BINANCE_READ_ONLY | {"enableWithdrawals": True}}, bot)
    with structlog.testing.capture_logs() as logs:
        code = await cli._run(REPO / "config" / "config.yaml")
    assert code == 2
    assert pipelines == []  # не стартовали
    assert [e["exchange"] for e in logs if e["event"] == "api_key_not_read_only"] == ["binance"]
    assert len(bot.sent) == 1 and bot.sent[0][0] == 99 and "binance" in bot.sent[0][1]
    assert apps[0].closed and all(ex.closed for ex in exchanges.values())  # type: ignore[attr-defined]


async def test_run_warns_once_about_unchecked_or_unbound_keys_and_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from arbmon.alerts.queue import ChatKind
    from tests.unit.test_keycheck import BINANCE_READ_ONLY

    apps, pipelines, _ = install_run_fakes(
        monkeypatch, {"binance": BINANCE_READ_ONLY | {"ipRestrict": False}, "mexc": None}, None)
    code = await cli._run(REPO / "config" / "config.yaml")
    assert code == 0
    assert len(pipelines) == 1 and pipelines[0].started  # type: ignore[attr-defined]
    admin = [m.text for m in apps[0].queue.messages  # type: ignore[attr-defined]
             if m.kind is ChatKind.ADMIN]
    assert len(admin) == 1 and "binance" in admin[0] and "mexc" in admin[0]


# --- ошибки CLI печатаются без подписанных URL; права файлов как у юнита systemd ---

SIGNED = RuntimeError(
    "binance GET https://api.binance.com/sapi/v1/capital/config/getall?timestamp=1&signature=deadbeef")


def test_record_once_prints_only_the_redacted_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    async def failing_capture(*args: object, **kwargs: object) -> Path:
        raise SIGNED

    monkeypatch.setattr(cli, "capture_fixture", failing_capture)
    assert cli.main(["record-once", "binance", "--out", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "?<redacted>" in out and "deadbeef" not in out


def test_network_codes_prints_only_the_redacted_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    async def failing_rows(*args: object, **kwargs: object) -> list[object]:
        raise SIGNED

    monkeypatch.setattr("arbmon.ops.network_codes.load_rows", failing_rows)
    assert cli.main(["network-codes", "--config", str(REPO / "config" / "config.yaml")]) == 1
    out = capsys.readouterr().out
    assert "?<redacted>" in out and "deadbeef" not in out


def test_main_sets_the_service_umask_before_anything_else(monkeypatch: pytest.MonkeyPatch) -> None:
    real_umask = os.umask
    calls: list[int] = []

    def spy(mask: int) -> int:
        calls.append(mask)
        return real_umask(mask)

    monkeypatch.setattr(os, "umask", spy)
    previous = real_umask(0o022)
    try:
        with pytest.raises(SystemExit):
            cli.main(["no-such-command"])  # umask выставлен ещё до разбора аргументов
        assert calls == [0o077]  # ручной запуск создаёт файлы так же закрыто, как юнит systemd
        if os.name == "posix":  # umask в Windows хранит только бит записи
            assert real_umask(0o022) == 0o077
    finally:
        real_umask(previous)


def test_gitignore_covers_every_env_file_but_the_example() -> None:
    lines = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env*" in lines and "!.env.example" in lines and ".env" not in lines


def test_main_installs_a_crash_hook_that_redacts_the_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # после теста вернётся исходный хук
    with pytest.raises(SystemExit):
        cli.main(["no-such-command"])  # хук ставится ещё до разбора аргументов
    token = "123456:" + "A" * 35
    try:
        raise RuntimeError(f"POST https://api.telegram.org/bot{token}/sendMessage?chat_id=-100 failed")
    except RuntimeError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)  # так Python сообщает о необработанном сбое
    err = capsys.readouterr().err
    assert "Traceback (most recent call last)" in err and "RuntimeError" in err
    assert "bot<redacted>" in err and "A" * 35 not in err and "chat_id=-100" not in err

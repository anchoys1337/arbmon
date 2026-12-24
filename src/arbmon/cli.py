from __future__ import annotations

import argparse
import asyncio
import io
import os
import signal
import sys
from pathlib import Path
from typing import Any

import structlog
from aiogram import Dispatcher

from arbmon.alerts.handlers import build_router
from arbmon.alerts.queue import ChatKind, OutgoingMessage
from arbmon.alerts.telegram import AiogramSender
from arbmon.app import App, run_async
from arbmon.config import Secrets, load_config
from arbmon.core.clock import SystemClock
from arbmon.engine.pipeline import Pipeline
from arbmon.logs import configure_logging, install_excepthook, redact_error
from arbmon.ops.check import run_check, to_plain
from arbmon.ops.keycheck import (
    KeyCheck,
    check_keys,
    format_key_check,
    key_warning,
    refusal_text,
)
from arbmon.ops.smoke import format_smoke, smoke_exchange, smoke_exit_code
from arbmon.recorder.capture import capture_fixture
from arbmon.recorder.replay import format_replay, replay_currencies
from arbmon.sources.cex.client import can_fetch_currencies, make_exchange

DEFAULT_CONFIG = Path("config/config.yaml")
EXIT_KEY_NOT_READ_ONLY = 2
_ADMIN_NOTIFY_TIMEOUT_S = 10.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arbmon")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the monitor")
    run.add_argument("--config", default=str(DEFAULT_CONFIG))
    rec = sub.add_parser("record-once", help="capture a currencies fixture from one exchange")
    rec.add_argument("exchange")
    rec.add_argument("--out", default="tests/fixtures/cex/real")
    smoke = sub.add_parser("smoke-regions", help="check API access to all exchanges from here")
    smoke.add_argument("--config", default=str(DEFAULT_CONFIG))
    codes = sub.add_parser("network-codes", help="show derived network aliases and unknown codes")
    codes.add_argument("--config", default=str(DEFAULT_CONFIG))
    codes.add_argument("--from-dir", default=None, help="read <exchange>_currencies.json captures")
    chk = sub.add_parser("check", help="explain venues, statuses, routes and net for one coin")
    chk.add_argument("symbol", help="ticker like ONE, or chain:address like ethereum:0x...")
    chk.add_argument("--config", default=str(DEFAULT_CONFIG))
    rep = sub.add_parser("replay", help="replay recorded currency snapshots into status events")
    rep.add_argument("path", help="a recorded <exchange>.jsonl.gz or a directory with them")
    keys = sub.add_parser("key-check", help="verify that exchange API keys are read-only")
    keys.add_argument("--config", default=str(DEFAULT_CONFIG))
    return parser


async def _notify_admin_now(app: App, secrets: Secrets, text: str) -> None:
    # очередь Telegram ещё не запущена и не запустится: сообщаем напрямую, насколько получится
    bot, chat_id = app.bot, secrets.tg_admin_chat
    if bot is None or chat_id is None:
        return
    try:
        await asyncio.wait_for(AiogramSender(bot).send(chat_id, text, None),
                               _ADMIN_NOTIFY_TIMEOUT_S)
    except Exception as exc:
        structlog.get_logger().warning("admin_notify_failed", error=type(exc).__name__)


async def _keys_allow_start(app: App, secrets: Secrets, checks: list[KeyCheck]) -> bool:
    dangerous = [c for c in checks if c.verdict == "dangerous"]
    if dangerous:
        log = structlog.get_logger()
        for c in dangerous:
            log.error("api_key_not_read_only", exchange=c.exchange, detail=c.detail)
        await _notify_admin_now(app, secrets, refusal_text(dangerous))
        return False
    warning = key_warning(checks)
    if warning is not None:
        app.queue.put(OutgoingMessage(ChatKind.ADMIN, warning))
    return True


async def _run(config_path: Path) -> int:
    # try начинается до App.create — SIGTERM (main_task.cancel) или сбой создания
    # App/бирж/Pipeline на любом шаге ниже всё равно должны дойти до finally и закрыть уже
    # построенное, а не оставить сессию бота/биржи/SQLite висеть
    app: App | None = None
    exchanges: dict[str, Any] = {}
    pipeline: Pipeline | None = None
    dispatcher: Dispatcher | None = None
    try:
        main_task = asyncio.current_task()
        if main_task is not None and sys.platform != "win32":
            # systemd останавливает сервис через SIGTERM: отменяем главную задачу, чтобы finally
            # ниже закрыл биржи, сессию бота и SQLite (spec §6.9); в Windows такого обработчика нет
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main_task.cancel)
        config, secrets, clock = load_config(config_path), Secrets(), SystemClock()
        app = await App.create(config, secrets, clock)
        exchanges = {e.id: make_exchange(e.id, secrets.exchange_credentials(e.id))
                     for e in config.exchanges}
        # монитор не торгует, но ключ внутри ccxt смог бы: ключ с правом торговли или вывода —
        # отказ стартовать, а не строчка в логе, которую никто не прочтёт
        keyed = {i: ex for i, ex in exchanges.items() if secrets.exchange_credentials(i)}
        if not await _keys_allow_start(app, secrets, await check_keys(keyed)):
            return EXIT_KEY_NOT_READ_ONLY
        wallet_ids = {i for i in exchanges if can_fetch_currencies(i, secrets.exchange_credentials(i))}
        pipeline = Pipeline(config, clock, app.db, app.queue, app.sink, exchanges,
                            wallet_ids=wallet_ids)
        await pipeline.start()
        await pipeline.warm_up()
        pipeline.install(app.add_task)
        bot = app.bot
        if bot is not None:
            allowed = set(secrets.tg_allowed_user_ids)
            if not allowed:
                app.queue.put(OutgoingMessage(ChatKind.ADMIN, (
                    "⚠️ ARBMON_TG_ALLOWED_USER_IDS пуст: кнопки и команды никому не отвечают")))
            dispatcher = Dispatcher()
            dispatcher.include_router(build_router(pipeline, allowed))
            # сигналы остаются на asyncio.run; сессия закрывается один раз, в App.close
            app.add_task("bot_polling", lambda: dispatcher.start_polling(
                bot, handle_signals=False, close_bot_session=False))
        await app.run()
    except asyncio.CancelledError:
        return 0  # SIGTERM: штатная остановка, очистка выполняется в finally
    finally:
        if dispatcher is not None:
            try:
                await dispatcher.stop_polling()
            except RuntimeError:
                pass  # start_polling ещё не запускался (упали/остановились раньше) — нечего стопать
        if pipeline is not None:
            await pipeline.close()
        else:
            await asyncio.gather(*(ex.close() for ex in exchanges.values()), return_exceptions=True)
        if app is not None:
            await app.close()
    return 0


async def _check(target: str, config_path: Path) -> int:
    report, failures = await run_check(load_config(config_path), Secrets().exchange_credentials,
                                       SystemClock(), target)
    for exchange, error in sorted(failures.items()):
        print(f"{exchange}: FAIL {error}")
    print(to_plain(report))
    return 0


async def _record_once(exchange: str, out: Path) -> int:
    try:
        path = await capture_fixture(exchange, Secrets().exchange_credentials(exchange), out)
    except Exception as exc:
        # трейсбек ccxt несёт URL подписанного запроса: в терминал — только очищенная строка
        print(redact_error(exc))
        return 1
    print(f"saved {path}")
    return 0


async def _smoke(config_path: Path) -> int:
    config = load_config(config_path)
    secrets = Secrets()
    results = await asyncio.gather(
        *(smoke_exchange(e.id, secrets.exchange_credentials(e.id)) for e in config.exchanges)
    )
    print(format_smoke(results))
    return smoke_exit_code(results)


async def _network_codes(config_path: Path, from_dir: str | None) -> int:
    from arbmon.ops.network_codes import load_rows, render_network_report
    from arbmon.registry.network_map import NetworkAliasMap

    try:
        config = load_config(config_path)
        rows = await load_rows(config, Secrets(), Path(from_dir) if from_dir else None)
        report = render_network_report(NetworkAliasMap.derive(rows, config.network_alias_overrides))
    except Exception as exc:
        print(redact_error(exc))  # тот же подписанный URL в тексте ошибки ccxt
        return 1
    print(report)
    return 0


async def _key_check(config_path: Path) -> int:
    config = load_config(config_path)
    secrets = Secrets()
    exchanges = {e.id: make_exchange(e.id, creds) for e in config.exchanges
                 if (creds := secrets.exchange_credentials(e.id))}
    try:
        checks = await check_keys(exchanges)
    finally:
        await asyncio.gather(*(ex.close() for ex in exchanges.values()), return_exceptions=True)
    for check in checks:
        print(format_key_check(check))
    return 1 if any(c.verdict == "dangerous" for c in checks) else 0


def _replay(path: Path) -> int:
    files = sorted(path.rglob("*.jsonl.gz")) if path.is_dir() else [path]
    for file in files:
        print(f"== {file}")
        print(format_replay(replay_currencies(file)))
    return 0


def main(argv: list[str] | None = None) -> int:
    # ручной запуск (record-once, check…) пишет те же data/ и записи, что и сервис: права как у
    # юнита systemd (UMask=0077), а не групповое/общее чтение по умолчанию
    os.umask(0o077)
    install_excepthook()
    # логи теперь не-ASCII (кириллица, эмодзи): на Windows при выводе в файл/пайп кодировка cp1251
    # уронила бы print внутри лог-вызова — пишем UTF-8, а непредставимое заменяем
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    configure_logging("INFO", json_output=args.command == "run")
    if args.command == "run":
        try:
            return run_async(_run(Path(args.config)))
        except KeyboardInterrupt:
            return 130  # Ctrl+C в терминале; очистка уже выполнена в _run
    if args.command == "record-once":
        return run_async(_record_once(args.exchange, Path(args.out)))
    if args.command == "smoke-regions":
        return run_async(_smoke(Path(args.config)))
    if args.command == "network-codes":
        return run_async(_network_codes(Path(args.config), args.from_dir))
    if args.command == "check":
        return run_async(_check(args.symbol, Path(args.config)))
    if args.command == "replay":
        return _replay(Path(args.path))
    if args.command == "key-check":
        return run_async(_key_check(Path(args.config)))
    return 2

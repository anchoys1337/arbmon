from __future__ import annotations

import logging

import pytest
import structlog

from arbmon.logs import configure_logging, redact, redact_error

TOKEN = "123456:" + "A" * 35
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage?chat_id=-100&text=x"


def test_redact_bot_tokens_queries_and_api_key_headers() -> None:
    assert redact(URL) == "https://api.telegram.org/bot<redacted>/sendMessage?<redacted>"
    assert redact(f"token {TOKEN} leaked") == "token bot<redacted> leaked"
    signed = "binance GET https://api.binance.com/sapi/v1/capital/config/getall?timestamp=1&signature=deadbeef"
    assert redact(signed) == "binance GET https://api.binance.com/sapi/v1/capital/config/getall?<redacted>"
    headers = ("{'X-MBX-APIKEY': 'k1', 'OK-ACCESS-KEY': 'k2', 'OK-ACCESS-PASSPHRASE': 'p', "
               "'OK-ACCESS-SIGN': 's', 'X-BAPI-API-KEY': 'k3', 'X-BAPI-SIGN': 's2', 'ApiKey': 'k4'}")
    cleaned = redact(headers)
    for secret in ("'k1'", "'k2'", "'p'", "'s'", "'k3'", "'s2'", "'k4'"):
        assert secret not in cleaned
    assert "X-MBX-APIKEY=<redacted>" in cleaned and "ApiKey=<redacted>" in cleaned
    assert redact("x-bapi-sign: abc123") == "x-bapi-sign=<redacted>"
    assert redact("нужно ≥ 3.0%? да") == "нужно ≥ 3.0%? да"  # вопрос в тексте — не query string


def test_redact_error_keeps_type_and_hides_signature() -> None:
    text = redact_error(RuntimeError(f"binance GET {URL}"))
    assert text.startswith("RuntimeError: binance GET ") and TOKEN not in text and "chat_id" not in text


def test_structlog_exception_output_is_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_output=True)
    try:
        raise RuntimeError(f"ClientResponseError: 502, url='{URL}'")
    except RuntimeError:
        structlog.get_logger().exception("telegram_send_failed", url=URL)
    out = capsys.readouterr().out
    assert "A" * 35 not in out and "chat_id" not in out
    assert "bot<redacted>" in out and "Traceback" in out


def test_json_logs_keep_cyrillic_readable(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_output=True)
    structlog.get_logger().info("telegram_message", text="🟢 депозит открыт")
    out = capsys.readouterr().out
    assert "🟢 депозит открыт" in out and "\\u" not in out


def test_stdlib_loggers_share_the_stream_and_are_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_output=True)
    try:
        raise RuntimeError(f"Cannot fetch {URL}")
    except RuntimeError:
        logging.getLogger("aiogram.dispatcher").exception("Failed to fetch updates: %s", URL)
    out = capsys.readouterr().out
    assert "Failed to fetch updates" in out and "Traceback" in out  # трейсбек тоже прошёл фильтр
    assert "A" * 35 not in out and "chat_id" not in out
    assert logging.getLogger("ccxt").getEffectiveLevel() == logging.WARNING

from __future__ import annotations

import logging
import re
import sys
import traceback
from types import TracebackType

import structlog
from structlog.types import EventDict, WrappedLogger

# URL запроса бирж несёт подпись и ключ в query string, а URL Telegram — токен бота прямо в пути;
# оба попадают в тексты исключений aiohttp/aiogram/ccxt, а оттуда — в журнал и в чаты
_URL_QUERY = re.compile(r"(\bhttps?://[^\s?#\"'<>]*)\?[^\s\"'<>]*")
_BOT_TOKEN = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_BARE_TOKEN = re.compile(r"(?<![A-Za-z0-9_])\d+:[A-Za-z0-9_-]{30,}")
# так ccxt печатает заголовки запроса на DEBUG: ключ, пароль и подпись
_API_HEADERS = re.compile(
    r"\b(X-MBX-APIKEY|OK-ACCESS-KEY|OK-ACCESS-PASSPHRASE|OK-ACCESS-SIGN|X-BAPI-API-KEY|"
    r"X-BAPI-SIGN|ApiKey)['\"]?\s*[:=]\s*['\"]?[^'\"\s,;&}]+",
    re.IGNORECASE,
)
_HANDLER_NAME = "arbmon"
_STDLIB_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def redact(text: str) -> str:
    # query string — до токена: подстановка "<redacted>" внутри пути оборвала бы поиск URL
    text = _URL_QUERY.sub(r"\1?<redacted>", text)
    text = _BOT_TOKEN.sub("bot<redacted>", text)
    text = _BARE_TOKEN.sub("bot<redacted>", text)
    return _API_HEADERS.sub(lambda m: f"{m.group(1)}=<redacted>", text)


def redact_error(exc: BaseException) -> str:
    # BaseException (не Exception): этой же функцией размечают результаты
    # asyncio.gather(..., return_exceptions=True) в ops/check.py и engine/pipeline.py
    return f"{type(exc).__name__}: {redact(str(exc))[:160]}"


def _redacting_excepthook(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    sys.stderr.write(redact("".join(traceback.format_exception(exc_type, exc, tb))))


def install_excepthook() -> None:
    # необработанный сбой Python печатает сам, мимо logging и его чистки: трейсбек с токеном бота
    # или подписанным URL ушёл бы в journald как есть
    sys.excepthook = _redacting_excepthook


def _redact_event(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    # после format_exc_info: отрисованный трейсбек — тоже строка события, и чистится вместе с ним
    for key, value in event_dict.items():
        if isinstance(value, str):
            event_dict[key] = redact(value)
    return event_dict


class RedactingFormatter(logging.Formatter):
    """Строки aiogram/aiohttp/ccxt (stdlib logging) проходят ту же чистку, включая трейсбеки."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def configure_logging(level: str = "INFO", json_output: bool = True) -> None:
    # ensure_ascii=False: тексты алертов в логе остаются читаемыми, а не \u-последовательностями
    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer(ensure_ascii=False)
        if json_output else structlog.dev.ConsoleRenderer()
    )
    numeric_level = logging.getLevelNamesMapping()[level.upper()]
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            _redact_event,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=False,
    )
    # без своего обработчика stdlib-логи шли бы в stderr мимо фильтра (lastResort)
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(RedactingFormatter(_STDLIB_FORMAT))
    root = logging.getLogger()
    for old in [h for h in root.handlers if h.get_name() == _HANDLER_NAME]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(numeric_level)
    # на DEBUG ccxt печатает запросы целиком, с заголовками ключей; ниже WARNING он не нужен
    logging.getLogger("ccxt").setLevel(logging.WARNING)

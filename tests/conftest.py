from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def reset_structlog_between_tests() -> Iterator[None]:
    # configure_logging привязывает structlog к текущему sys.stdout; после теста с capsys этот поток закрыт, и следующий тест с логами падал бы с «I/O operation on closed file». Сброс к умолчаниям сохраняет логи, которые pytest показывает у упавшего теста.
    yield
    structlog.reset_defaults()
    # то же для stdlib-обработчика, который configure_logging вешает на корневой логгер
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler.get_name() == "arbmon":
            root.removeHandler(handler)


@pytest.fixture(autouse=True)
def restore_umask() -> Iterator[None]:
    # cli.main() выставляет umask 077 на весь процесс: тесты, вызывающие main(), не должны
    # менять права файлов, которые создают следующие тесты
    mask = os.umask(0o022)
    os.umask(mask)
    yield
    os.umask(mask)


@pytest.fixture(autouse=True)
def restore_excepthook() -> Iterator[None]:
    # cli.main() ставит свой sys.excepthook на весь процесс: следующие тесты должны видеть исходный
    hook = sys.excepthook
    yield
    sys.excepthook = hook


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES

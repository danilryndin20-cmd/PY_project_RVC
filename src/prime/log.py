"""Журнал: подробно в файл logs/prime.log, на экран — только предупреждения и ошибки.

Секреты в журнал не попадают: фильтр заменяет пароль базы и токен бота на ***
в любом сообщении, включая трассировку исключения.
"""

from __future__ import annotations

import logging
from pathlib import Path


class HideSecrets(logging.Filter):
    """Заменить известные секреты на *** в тексте записи журнала."""

    def __init__(self, values: list[str]) -> None:
        super().__init__()
        self.values = values

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = None
        for value in self.values:
            message = message.replace(value, "***")
        record.msg, record.args = message, None
        return True


def setup_logging(log_file: Path, hidden: list[str], verbose: bool = False) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)

    to_file = logging.FileHandler(log_file, encoding="utf-8")
    to_file.setLevel(logging.INFO)
    to_file.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    )

    to_screen = logging.StreamHandler()
    to_screen.setLevel(logging.INFO if verbose else logging.WARNING)
    to_screen.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    hide = HideSecrets(hidden)
    for handler in (to_file, to_screen):
        handler.addFilter(hide)

    logging.basicConfig(level=logging.INFO, handlers=[to_file, to_screen], force=True)

    # urllib3 (на нём стоит requests) на уровне DEBUG пишет адрес каждого запроса,
    # а в адресе Telegram Bot API стоит токен. Держим шумные библиотеки на WARNING.
    for noisy in ("urllib3", "matplotlib", "PIL", "sqlalchemy"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

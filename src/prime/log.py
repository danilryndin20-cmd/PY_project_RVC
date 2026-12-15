"""Журнал: подробно в файл logs/prime.log, на экран — только предупреждения и ошибки.

Секреты в журнал не попадают: фильтр заменяет пароль базы и токен бота на ***
в любом сообщении, включая трассировку исключения.
"""

from __future__ import annotations

import logging
from pathlib import Path


class HideSecrets(logging.Filter):#наследуется от стандартного класса logging.Filter
    """Заменить известные секреты на *** в тексте записи журнала."""

    def __init__(self, values: list[str]) -> None: #  values: list[str] - значения которые надо скрыть из конфига 
        super().__init__()
        self.values = values

    def filter(self, record: logging.LogRecord) -> bool:#LogRecord — это объект, содержащий информацию о конкретном событии журнала
        message = record.getMessage() # Метод getMessage() возвращает уже сформированный текст сообщения с подставленными аргументами.
        # Когда возникает исключение, Python может вывести не только сообщение об ошибке, но и traceback — последовательность вызовов функций, которые привели к ошибке. В этом тексте тоже могут оказаться пароли и токены
        # Поэтому мы сначала добавляем текст исключения к основному сообщению, а уже потом маскируем секреты.
        if record.exc_info:
            message += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = None#После этого очищаем record.exc_info и record.exc_text, чтобы стандартный механизм логирования не добавил необработанный текст исключения повторно
        for value in self.values:
            message = message.replace(value, "***")
        record.msg, record.args = message, None
        return True


def setup_logging(log_file: Path, hidden: list[str], verbose: bool = False) -> None:#После этого очищаем record.exc_info и record.exc_text, чтобы стандартный механизм логирования не добавил необработанный текст исключения повторно
    log_file.parent.mkdir(parents=True, exist_ok=True)# verbose	- Включение подробного вывода в терминале

    to_file = logging.FileHandler(log_file, encoding="utf-8")
    to_file.setLevel(logging.INFO)
    to_file.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    )

    to_screen = logging.StreamHandler()
    to_screen.setLevel(logging.INFO if verbose else logging.WARNING)
    to_screen.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    hide = HideSecrets(hidden) # Мы создаём один объект фильтра и подключаем его к обоим обработчикам
    for handler in (to_file, to_screen):
        handler.addFilter(hide)

    logging.basicConfig(level=logging.INFO, handlers=[to_file, to_screen], force=True)#force=True позволяет заменить ранее установленные обработчики логирования новыми.

    
    #в адресе Telegram Bot API стоит токен. Держим шумные библиотеки на WARNING.
    #Ограничение сообщений сторонних библиотек
    for noisy in ("urllib3", "matplotlib", "PIL", "sqlalchemy"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

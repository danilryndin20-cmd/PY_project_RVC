"""Один вход в сеть: тайм-аут, ограниченные повторы с паузой, понятная причина сбоя.

Повторяем только то, что может пройти со второго раза: тайм-аут, обрыв связи,
429 (слишком часто) и 5xx (сбой на стороне сервера). 403 и прочие 4xx — один запрос:
сервер отказал, и повтор ответит тем же.
"""

import logging
import os
import time
from dataclasses import dataclass

import requests

log = logging.getLogger(__name__)

TIMEOUT = (5, 15)            # секунд: на соединение и на ответ
ATTEMPTS = 3                 # всего попыток на один адрес, включая первую
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_WAIT = 30                # секунд: потолок паузы, даже если сервер просит больше
HEADERS = {"User-Agent": "prime-monitor/0.1 (student project)"}


@dataclass
class Stats:
    """Сколько HTTP-запросов ушло в сеть: для проверки «повтор без запросов»."""

    requests: int = 0


STATS = Stats()


class FetchError(Exception):
    """Источник не дал корректного ответа. reason — для журнала и отчёта."""

    def __init__(self, reason: str, attempts: int, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason, self.attempts, self.status = reason, attempts, status


def _pause(attempt: int) -> float:
    """Пауза перед следующей попыткой: base, 2·base, … секунд. base — из PRIME_RETRY_PAUSE."""
    base = float(os.environ.get("PRIME_RETRY_PAUSE") or "1")
    return base * 2 ** (attempt - 1)


def get(url: str, params: dict | None = None, attempts: int = ATTEMPTS) -> bytes:
    """Скачать ответ. Вернуть байты или поднять FetchError с причиной и числом попыток."""
    for attempt in range(1, attempts + 1):
        STATS.requests += 1
        try:
            response = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as error:
            reason = f"{type(error).__name__}: нет ответа или обрыв связи"
            status = None
        else:
            if response.ok:
                return response.content
            status = response.status_code
            if status not in RETRY_STATUSES:
                # 403 — доступ запрещён, 404 — не тот адрес: повтор не поможет.
                raise FetchError(f"код {status}, повтор не поможет", attempt, status)
            reason = f"код {status}"
        if attempt == attempts:
            raise FetchError(f"{reason}, попыток: {attempt}", attempt, status)

        wait = _pause(attempt)
        if status == 429:
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                wait = min(int(retry_after), MAX_WAIT)
        log.warning("попытка %d из %d: %s, ждём %.1f с", attempt, attempts, reason, wait)
        time.sleep(wait)
    raise AssertionError("недостижимо")

"""Отправка в Telegram: два метода Bot API — sendMessage и sendPhoto.

Токен стоит прямо в адресе запроса (…/bot<токен>/sendMessage). Поэтому:
* urllib3 держим на WARNING (см. log.py), иначе адрес с токеном уедет в журнал;
* текст ошибок requests тоже может содержать адрес — журнал маскирует токен фильтром.

Повторы осторожные: отправка сообщения не идемпотентна. Если ответ не пришёл
по тайм-ауту, сообщение могло уже дойти — такой запрос не повторяем, чтобы
не прислать дубль. Повторяем только явный отказ сервера: 429 и 5xx.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import requests

from prime.markup import plain

log = logging.getLogger(__name__) #сообщения будут обрабатываться механизмом логирования, который мы настроили в log.py

API = "https://api.telegram.org/bot{token}/{method}"
TIMEOUT = (5, 30)
ATTEMPTS = 3 # Максимум три попытки выполнить запрос в рамках одного вызова _call()
MAX_LEN = 4096


class TelegramError(Exception):
    pass


def _call(token: str, method: str, data: dict, files: dict | None = None) -> dict: #Основная функция выполнения HTTP-запросов
    url = API.format(token=token, method=method)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = requests.post(url, data=data, files=files, timeout=TIMEOUT) # отправка сообщения согласно данным
        except requests.ConnectionError as error:
            # Соединение не установилось — сообщение точно не ушло, повтор безопасен.
            if attempt == ATTEMPTS or isinstance(error, requests.ReadTimeout): # isinstance() проверяет принадлежность объекта к указанному классу или его подклассам
                raise TelegramError(f"{method}: {type(error).__name__}") from None
            time.sleep(2 ** (attempt - 1)) #Если попытки ещё не закончились, она делает паузу и пытается отправить запрос повторно, exponential backoff — экспоненциальное увеличение интервала между повторными попытками
            continue
        except requests.Timeout as error:#Повтор может создать дубль
            raise TelegramError(f"{method}: {type(error).__name__}, сообщение могло дойти — не повторяем") from None
        if response.ok:
            return response.json()#возвравращаем ответ сервера
        if response.status_code in (429, 500, 502, 503, 504) and attempt < ATTEMPTS:
            wait = 2 ** (attempt - 1)
            if response.status_code == 429:#Слишком много запросов
                wait = int(response.json().get("parameters", {}).get("retry_after", wait))
            log.warning("Telegram %s: код %d, ждём %d с", method, response.status_code, wait)
            time.sleep(min(wait, 30))
            if files:
                for f in files.values():
                    f.seek(0)#сбрвсываем порядок файлов до нуля
            continue
        description = response.json().get("description", "") if response.headers.get(
            "content-type", "").startswith("application/json") else ""
        raise TelegramError(f"{method}: код {response.status_code} {description}")
    raise TelegramError(f"{method}: попытки кончились")


def send_message(token: str, chat_id: str, text: str, html: bool = False) -> None:
    """Отправить текст. html=True — с разметкой Telegram (<b>, <i>, <pre>).

    Если Telegram не принял разметку (код 400 «can't parse entities»), сообщение
    не ушло — безопасно отправить тот же текст без тегов. Длинный текст тоже
    отправляем без тегов: обрезка посередине тега сломала бы разметку.
    """
    data = {"chat_id": chat_id, "disable_web_page_preview": "true"}
    if html and len(text) <= MAX_LEN:
        try:
            _call(token, "sendMessage", {**data, "text": text, "parse_mode": "HTML"})#**data - распаковка словаря
            return
        except TelegramError as error:#мы обрабатываем не любую ошибку Telegram, а только ошибку разметки
            if "can't parse entities" not in str(error):
                raise
            log.warning("Telegram не принял разметку, отправляем текст без неё")
    if html:
        text = plain(text)
    if len(text) > MAX_LEN:
        text = text[: MAX_LEN - 20] + "\n…(обрезано)"
    _call(token, "sendMessage", {**data, "text": text})


def send_photo(token: str, chat_id: str, path: Path, caption: str = "", html: bool = False) -> None:
    """Картинка с подписью. html=True — подпись с разметкой; лимит 1024 символа считается
    по тексту без тегов, поэтому размеченную подпись не обрезаем (это делает вызывающий)."""
    data = {"chat_id": chat_id, "caption": caption if html else caption[:1024]}
    if html:
        try:
            with open(path, "rb") as photo: # Открытие изображения режим бин чтенияы
                _call(token, "sendPhoto", {**data, "parse_mode": "HTML"}, files={"photo": photo})
            return
        except TelegramError as error:
            if "can't parse entities" not in str(error):
                raise
            log.warning("Telegram не принял разметку подписи, отправляем без неё")
            data["caption"] = plain(caption)[:1024]
    with open(path, "rb") as photo:
        _call(token, "sendPhoto", data, files={"photo": photo})

#chat_ids нужна для получения идентификаторов чатов, в которые наш Telegram-бот сможет отправлять отчёты
def chat_ids(token: str) -> list[tuple[str, str]]:
    """Чаты, писавшие боту: (chat_id, название). Нужно один раз, чтобы узнать свой chat_id."""
    data = _call(token, "getUpdates", {})
    seen: dict[str, str] = {} # В этом словаре мы будем хранить все найденные чаты
    for update in data.get("result", []):
        message = update.get("message") or update.get("channel_post") or {}
        chat = message.get("chat") or {}
        if "id" in chat:
            seen[str(chat["id"])] = chat.get("title") or chat.get("username") or chat.get("first_name", "")
    return list(seen.items())

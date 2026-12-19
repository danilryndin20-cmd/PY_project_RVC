"""Отправка в Telegram: два метода Bot API — sendMessage и sendPhoto (и getUpdates для бота).

Токен стоит прямо в адресе запроса (…/bot<токен>/sendMessage). Поэтому:
* urllib3 держим на WARNING (см. log.py), иначе адрес с токеном уедет в журнал;
* текст ошибок requests в сообщения не попадает: только тип исключения и код ответа.

Чтение и отправка повторяются по-разному.

* Чтение (getUpdates, getMe) побочных эффектов не имеет: повторяем тайм-ауты, обрывы, 429 и 5xx.
* Отправка не идемпотентна. Повторяем только случаи, когда Telegram точно не принял запрос:
  соединение не установилось (ConnectTimeout) или явный отказ 429 «слишком часто».
  5xx, потерянный ответ и обрыв после отправки — «неизвестно, дошло ли» (DeliveryUnknown):
  такое сообщение не повторяется автоматически, его сверяют с чатом (prime resolve).
  Однократную доставку при неизвестном ответе гарантировать нельзя — только не создавать дубль сами.
* 4xx, кроме 429, — постоянный отказ (permanent): повтор того же запроса даст тот же ответ.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

import requests

from prime.markup import plain

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"
TIMEOUT = (5, 30)
ATTEMPTS = 3
MAX_LEN = 4096
MAX_WAIT = 30
READ_METHODS = {"getUpdates", "getMe"}
UNKNOWN_STATUSES = {500, 502, 503, 504}


class TelegramError(Exception):
    """Отказ Telegram. status — код HTTP, если ответ был; permanent — повтор не поможет."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def permanent(self) -> bool:
        return self.status is not None and 400 <= self.status < 500 and self.status != 429


class DeliveryUnknown(TelegramError):
    """После потери ответа или 5xx нельзя утверждать, что сообщение не доставлено."""


def _json(response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _retry_after(response, default: float) -> float:
    try:
        return min(float(_json(response).get("parameters", {}).get("retry_after", default)), MAX_WAIT)
    except (TypeError, ValueError):
        return default


def _call(token: str, method: str, data: dict, files: dict | None = None) -> dict:
    url = API.format(token=token, method=method)
    read = method in READ_METHODS
    for attempt in range(1, ATTEMPTS + 1):
        last = attempt == ATTEMPTS
        if files:
            for f in files.values():
                f.seek(0)
        try:
            response = requests.post(url, data=data, files=files, timeout=TIMEOUT)
        except requests.ConnectTimeout as error:
            # Соединение не установлено — запрос до Telegram не дошёл, повтор безопасен.
            if last:
                raise TelegramError(f"{method}: {type(error).__name__}") from None
            time.sleep(2 ** (attempt - 1))
            continue
        except requests.RequestException as error:
            if read and not last:
                time.sleep(2 ** (attempt - 1))
                continue
            if read:
                raise TelegramError(f"{method}: {type(error).__name__}") from None
            raise DeliveryUnknown(f"{method}: {type(error).__name__}, сообщение могло дойти — не повторяем") from None
        status = response.status_code
        if response.ok:
            body = _json(response)
            if body:
                return body
            if read:
                raise TelegramError(f"{method}: ответ не распознан", status)
            raise DeliveryUnknown(f"{method}: ответ не распознан", status)
        if status == 429 or (read and status in UNKNOWN_STATUSES):
            if not last:
                wait = _retry_after(response, 2 ** (attempt - 1)) if status == 429 else 2 ** (attempt - 1)
                log.warning("Telegram %s: код %d, ждём %.0f с", method, status, wait)
                time.sleep(wait)
                continue
            raise TelegramError(f"{method}: код {status}, попытки кончились", status)
        if status in UNKNOWN_STATUSES:
            raise DeliveryUnknown(f"{method}: код {status}, сообщение могло дойти — не повторяем", status)
        description = _json(response).get("description", "")
        raise TelegramError(f"{method}: код {status} {description}".rstrip(), status)
    raise TelegramError(f"{method}: попытки кончились")


def get_updates(token: str, offset: int | str, timeout: int = 20) -> list[dict]:
    """Новые сообщения боту (длинный опрос). Чтение — повторы безопасны."""
    data = _call(token, "getUpdates", {"timeout": timeout, "offset": offset, "allowed_updates": '["message", "callback_query"]'})
    result = data.get("result")
    if not isinstance(result, list):
        raise TelegramError("getUpdates: ответ без списка обновлений")
    return result


def send_message(token: str, chat_id: str, text: str, html: bool = False) -> None:
    """Отправить текст. html=True — с разметкой Telegram (<b>, <i>, <pre>).

    Если Telegram не принял разметку (код 400 «can't parse entities»), сообщение
    не ушло — безопасно отправить тот же текст без тегов. Длинный текст тоже
    отправляем без тегов: обрезка посередине тега сломала бы разметку.
    """
    data = {"chat_id": chat_id, "disable_web_page_preview": "true"}
    header = re.match(r"<b>ПРАЙМ · отчёт на (\d{2}\.\d{2}\.\d{4})</b>", text)
    if header and html:
        data["reply_markup"] = day_keyboard(header[1])
    if html and len(text) <= MAX_LEN:
        try:
            _call(token, "sendMessage", {**data, "text": text, "parse_mode": "HTML"})
            return
        except TelegramError as error:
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
            with open(path, "rb") as photo:
                _call(token, "sendPhoto", {**data, "parse_mode": "HTML"}, files={"photo": photo})
            return
        except TelegramError as error:
            if "can't parse entities" not in str(error):
                raise
            log.warning("Telegram не принял разметку подписи, отправляем без неё")
            data["caption"] = plain(caption)[:1024]
    with open(path, "rb") as photo:
        _call(token, "sendPhoto", data, files={"photo": photo})


def chat_ids(token: str) -> list[tuple[str, str]]:
    """Чаты, писавшие боту: (chat_id, название). Нужно один раз, чтобы узнать свой chat_id."""
    data = _call(token, "getUpdates", {})
    seen: dict[str, str] = {}
    for update in data.get("result", []):
        message = update.get("message") or update.get("channel_post") or {}
        chat = message.get("chat") or {}
        if "id" in chat:
            seen[str(chat["id"])] = chat.get("title") or chat.get("username") or chat.get("first_name", "")
    return list(seen.items())


def day_keyboard(day):
    return json.dumps({"inline_keyboard": [[
        {"text": label, "callback_data": f"day:{tab}:{day}"}
        for tab, label in (("s", "Сводка"), ("d", "Детали"), ("m", "ЦБ и MOEX"))
    ]]}, ensure_ascii=False)


def acknowledge(token, query_id):
    _call(token, "answerCallbackQuery", {"callback_query_id": query_id})


def edit_day(token, chat, message_id, day, text):
    _call(token, "editMessageText", {
        "chat_id": chat, "message_id": message_id, "text": text,
        "reply_markup": day_keyboard(day), "parse_mode": "HTML", "disable_web_page_preview": "true",
    })


def period_photo(token, chat, image, caption, action, label, message_id=None):
    data = {"chat_id": chat, "reply_markup": json.dumps({"inline_keyboard": [
        [{"text": label, "callback_data": action}]]}, ensure_ascii=False)}
    if message_id is None:
        data.update(caption=caption, parse_mode="HTML")
        _call(token, "sendPhoto", data, files={"photo": image})
    else:
        data.update(message_id=message_id, media=json.dumps({
            "type": "photo", "media": "attach://photo", "caption": caption, "parse_mode": "HTML",
        }, ensure_ascii=False))
        _call(token, "editMessageMedia", data, files={"photo": image})


def calendar_message(token, chat, text, rows, message_id=None):
    data = {"chat_id": chat, "text": text, "parse_mode": "HTML",
            "reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False)}
    if message_id is None:
        return _call(token, "sendMessage", data)
    data["message_id"] = message_id
    return _call(token, "editMessageText", data)

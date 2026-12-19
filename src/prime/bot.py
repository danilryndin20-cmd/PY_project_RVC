"""Запрос сводки в личном чате владельца и разрешённых ID. Отдельный режим без изменения очереди и replay."""
import logging
import re
import time
from datetime import date, datetime, timedelta

from prime import access, charts, datepicker, mobile, pipeline, store, telegram
from prime.markup import esc, plain

log = logging.getLogger(__name__)


LEGACY_PROMISE = " — подробности в следующем сообщении"  # в сводках, сохранённых до исправления


PERIOD_MAX_DAYS = datepicker.MAX_DAYS
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def _parse_day(value: str) -> date:
    """ГГГГ-ММ-ДД или ДД.ММ.ГГГГ, строго; иначе ValueError."""
    if "." in value:
        day = datetime.strptime(value, "%d.%m.%Y").date()
        if day.strftime("%d.%m.%Y") != value:
            raise ValueError(value)
        return day
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError(value)
    return day


def answer(conn, settings, loader, text):
    """Ответ на /report ДАТА или /period С ПО; на остальное — подсказка.

    Очередь рассылки, таблица отчётов и позиция replay не меняются.
    """
    first = settings.first_day + timedelta(days=1)
    help_text = ("ПРАЙМ · Выберите команду\n/report — календарь отчётов\n/period — выбрать начало и конец периода\n\n"
                 f"Вручную:\n/report ДАТА — сводка, например /report 2026-08-23 или /report 23.08.2026\n"
                 f"/period С ПО — коротко по дням, до {PERIOD_MAX_DAYS} дат, например /period 20.08.2026 26.08.2026\n"
                 f"Доступные даты отчётов {first} … {settings.last_report_date}. "
                 "Отчёт на дату разбирает предыдущий день по UTC.")
    parts = text.split()
    command = parts[0].split("@")[0] if parts else ""
    try:
        days = [_parse_day(v) for v in parts[1:]]
        for day in days:
            pipeline.check_date(settings, day)
    except (ValueError, pipeline.OutOfHistory):
        return help_text
    if command == "/report" and len(days) == 1:
        return _report(conn, settings, loader, days[0])
    if command == "/period" and len(days) == 2 and days[0] <= days[1]:
        if (days[1] - days[0]).days + 1 > PERIOD_MAX_DAYS:
            return f"Не больше {PERIOD_MAX_DAYS} дат за раз.\n\n" + help_text
        return _period(conn, settings, loader, days[0], days[1])
    return help_text


def _report(conn, settings, loader, day: date) -> str:
    key = day.isoformat()
    row = conn.execute("select text, day from reports where report_date=?", (key,)).fetchone()
    if row:
        details = [r["message"] for r in conn.execute(
            "select message from report_anomalies where report_date=? and fired=1 and incident_start=? "
            "and message is not null order by kind, rule", (key, row["day"]))]
        return "\n\n".join(["Сохранённая сводка\n" + row["text"].replace(LEGACY_PROMISE, ""), *details])
    result = pipeline.compute(conn, settings, loader, day, alert_charts=False)
    details = [plain(a.text) for a in getattr(result, "alerts", []) if a.is_new]
    return "\n\n".join(["По запросу · без рассылки\n" + plain(result.summary), *details])


def _num(v, digits: int = 0) -> str:
    if v is None or v != v:  # None или NaN
        return "—"
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def _day_values(conn, settings, loader, report_date: date):
    """Одна строка периода: показатели анализируемого дня, достоверность, сработавшие правила."""
    key = report_date.isoformat()
    saved = conn.execute("select reliable from reports where report_date=?", (key,)).fetchone()
    if saved:
        values = {r["metric"]: r["value"] for r in conn.execute(
            "select metric, value from report_metrics where report_date=? and period='day'", (key,))}
        reliable = bool(saved["reliable"])
        fired = [r["title"] for r in conn.execute(
            "select title from report_anomalies where report_date=? and fired=1 order by kind, rule", (key,))]
    else:
        result = pipeline.compute(conn, settings, loader, report_date, alert_charts=False)
        values = {r["metric"]: r["value"] for r in result.rows if r["period"] == "day"}
        reliable = result.window.reliable(result.window.day)
        fired = [e.rule.title for e in result.evaluations if e.fired]
    return report_date - timedelta(days=1), values, reliable, fired


def _day_line(conn, settings, loader, report_date: date) -> str:
    day, values, reliable, fired = _day_values(conn, settings, loader, report_date)
    head = f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
    if not reliable:
        return f"{head}: ⛔ данные за день недостоверны"
    revenue = values.get("revenue")
    body = (f"{head}: {_num(revenue / 1e6 if revenue is not None else None, 2)} млн ₽ · "
            f"платежей {_num(values.get('payments_ok'))} · новых {_num(values.get('subs_started'))} · "
            f"отмен {_num(values.get('subs_ended'))}")
    return body + (" · 🚨 " + ", ".join(fired) if fired else "")


def _period(conn, settings, loader, first: date, last: date) -> str:
    lines = [f"Период: отчёты {first:%d.%m.%Y} … {last:%d.%m.%Y} (данные за предыдущий день по UTC)",
             "день: выручка · успешных платежей · новых подписок · отмен · 🚨 правило сработало в этот день "
             "(в чат тревога приходит один раз за инцидент)"]
    day = first
    while day <= last:
        lines.append(_day_line(conn, settings, loader, day))
        day += timedelta(days=1)
    lines.append("Подробности дня: /report ДАТА")
    return "\n".join(lines)


def rich_report(conn, settings, loader, text):
    """Ответ на /report в оформлении рассылки: HTML-сводка, каскад, тревоги с графиками.

    Сохранённый день — сообщения из outbox (тот же текст и картинки, что ушли по расписанию).
    Новый день — расчёт в памяти с картинками. None — ответить обычным текстом (answer).
    """
    parts = text.split()
    if len(parts) != 2 or parts[0].split("@")[0] != "/report":
        return None
    try:
        day = _parse_day(parts[1])
        pipeline.check_date(settings, day)
    except (ValueError, pipeline.OutOfHistory):
        return None
    key = day.isoformat()
    rows = conn.execute("select kind, text, photo from outbox where report_date=? "
                        "order by kind != 'summary', key", (key,)).fetchall()
    # Сводки старого формата пересчитываем в памяти, не меняя отправленную историю.
    if (rows and rows[0]["kind"] == "summary"
            and (loader is None or rows[0]["text"].startswith("<b>ПРАЙМ · отчёт на "))):
        prefix = "" if loader is not None else "Сохранённая сводка\n"
        return [(r["kind"], (prefix if r["kind"] == "summary" else "") + r["text"], r["photo"])
                for r in rows]
    if loader is None and conn.execute("select 1 from reports where report_date=?", (key,)).fetchone():
        return None  # сводка сохранена без очереди (--no-send): отдаём сохранённый текст
    result = pipeline.compute(conn, settings, loader, day)
    return [("summary", mobile.page(result), result.chart),
            *[(a.kind, mobile.alert_text(result, a), result.alert_charts.get(a.key)) for a in result.alerts if a.is_new]]


def handle(conn, settings, loader, update):
    # Фиксируем ID до ответа. При потере связи пользователь может повторить команду.
    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
        return
    uid = update["update_id"]
    if uid < int(store.get_state(conn, "bot_offset") or 0):
        return
    store.set_state(conn, "bot_offset", str(uid + 1))
    if "callback_query" in update:
        try:
            _callback(conn, settings, loader, update["callback_query"])
        except telegram.TelegramError as error:
            log.warning("Кнопка Telegram: %s", error)
        except Exception:
            log.exception("Не удалось обновить отчёт")
        return
    msg = update.get("message")
    if not isinstance(msg, dict):
        return
    chat, sender = msg.get("chat"), msg.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return
    cid, timestamp, text = chat.get("id"), msg.get("date"), msg.get("text")
    if (chat.get("type") != "private" or type(cid) is not int or cid <= 0
            or type(sender.get("id")) is not int or sender["id"] != cid
            or type(timestamp) not in (float, int) or not time.time() - 300 <= timestamp <= time.time() + 30
            or not isinstance(text, str) or not text.strip()):
        return
    to = str(cid)
    text = access.KEYS.get(text.strip(), text.strip())
    if not text.startswith(("/", "@")):
        return
    try:
        if not access.allowed(conn, settings, to):
            if text.split()[0].split("@")[0] == "/start":
                access.claim(conn, settings, sender)
            return
        if text.startswith("@"):
            access.invite(conn, settings, to, text)
            return
        if text.split()[0].split("@")[0] == "/add":
            args = text.split(maxsplit=1)
            access.invite(conn, settings, to, args[1] if len(args) == 2 else "")
            return
        if text == "/access":
            access.panel(conn, settings, to)
            return
        if text.split()[0].split("@")[0] == "/start":
            access.home(settings, to)
            return
        parts = text.split()
        command = parts[0].split("@")[0]
        if len(parts) == 1 and command in ("/report", "/period"):
            mode = "r" if command == "/report" else "p"
            telegram.calendar_message(settings.telegram_token, to, *datepicker.view(settings, mode))
            return
        if len(parts) == 3 and command == "/period":
            try:
                first, last = map(_parse_day, parts[1:])
                if _valid_period(settings, first, last):
                    _send_period(conn, settings, loader, to, first, last)
                    return
            except ValueError:
                pass
        rich = rich_report(conn, settings, loader, msg["text"])
        if rich is not None:
            for kind, text, photo in rich:
                pipeline.send_one(settings, kind, text, photo, chat=to)
            return
        reply = answer(conn, settings, loader, msg["text"])
    except Exception:
        log.exception("Расчёт по запросу не выполнен")
        reply = "Не удалось рассчитать отчёт. Проверьте журнал и повторите команду."
    telegram.send_message(settings.telegram_token, to, reply)


def listen(conn, settings, loader):
    if not settings.telegram_enabled or not settings.telegram_chat_id.isdecimal():
        raise ValueError("Для bot нужен токен и числовой ID личного чата")
    log.info("Ожидание команд в личном чате")
    while True:
        try:
            offset = store.get_state(conn, "bot_offset") or 0
            for update in telegram.get_updates(settings.telegram_token, offset):
                if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                    handle(conn, settings, loader, update)
        except telegram.TelegramError as error:
            log.warning("Ошибка при работе с ботом: %s", error)
            time.sleep(10)
        except KeyboardInterrupt:
            return


def _valid_period(settings, first, last):
    return (settings.first_day < first <= last <= settings.last_report_date
            and (last - first).days < PERIOD_MAX_DAYS)


def _send_period(conn, settings, loader, chat, first, last, show_new=False, message_id=None):
    days = [_day_values(conn, settings, loader, first + timedelta(days=n))
            for n in range((last - first).days + 1)]
    lines = [f"<b>{days[0][0]:%d.%m}–{days[-1][0]:%d.%m.%Y} · данные по UTC</b>",
             f"Отчёты с {first:%d.%m} по {last:%d.%m}", ""]
    events = {}
    for day, values, reliable, fired in days:
        for event in fired if reliable else ["Неполные данные"]:
            events.setdefault(event, []).append(day.strftime("%d.%m"))
    for event, dates in events.items():
        label = f"{esc(event)} · {', '.join(dates)}"
        if "отмен" in event.lower():
            total = sum(v.get("subs_ended") or 0 for _, v, ok, titles in days if ok and event in titles)
            label += f" — всего {_num(total)} отмен"
        lines.append(label)
    if not events:
        lines.append("Аномалий не обнаружено.")
    if len("\n".join(lines)) > 940:
        lines[3:] = [esc(event) + f" · дней: {len(dates)}" for event, dates in events.items()]
    caption = "\n".join(lines)
    action = f"period:{int(not show_new)}:{first}:{last}"
    label = "Показать платежи" if show_new else "Показать новые подписки"
    try:
        with charts.period_image(days, show_new) as image:
            telegram.period_photo(settings.telegram_token, chat, image, caption, action, label, message_id)
    except telegram.TelegramError as error:
        if error.status != 400 or message_id is not None:
            raise
        telegram.send_message(settings.telegram_token, chat, _period(conn, settings, loader, first, last))


def _callback(conn, settings, loader, query):
    if not isinstance(query, dict) or not isinstance(query.get("id"), str):
        return
    msg, sender = query.get("message"), query.get("from")
    if not isinstance(msg, dict) or not isinstance(sender, dict):
        return
    chat = msg.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return
    uid, mid = sender.get("id"), msg.get("message_id")
    if (type(uid) is not int or uid <= 0 or uid != chat.get("id") or type(mid) is not int
            or not access.allowed(conn, settings, uid)):
        return
    token = settings.telegram_token
    telegram.acknowledge(token, query["id"])
    data = query.get("data")
    if not isinstance(data, str):
        return
    if data.startswith("guest:"):
        access.manage(conn, settings, str(uid), mid, data)
        return
    if data.startswith("cal:"):
        _calendar_action(conn, settings, loader, str(uid), mid, data[4:])
        return
    day = re.fullmatch(r"day:([sdm]):(\d{2}\.\d{2}\.\d{4})", data)
    period = re.fullmatch(r"period:([01]):(\d{4}-\d\d-\d\d):(\d{4}-\d\d-\d\d)", data)
    if day:
        when = _parse_day(day[2])
        if not _valid_period(settings, when, when):
            return
        result = pipeline.compute(conn, settings, loader, when, alert_charts=False)
        text = mobile.page(result, day[1])
        if plain(text) != msg.get("text"):
            telegram.edit_day(token, str(uid), mid, day[2], text)
    elif period:
        first, last = _parse_day(period[2]), _parse_day(period[3])
        if _valid_period(settings, first, last):
            _send_period(conn, settings, loader, str(uid), first, last, period[1] == "1", mid)


def _calendar_action(conn, settings, loader, chat, mid, action):
    kind, value = datepicker.parse(settings, action)
    token = settings.telegram_token
    if kind == "ignore":
        return
    if kind == "view":
        telegram.calendar_message(token, chat, *value, message_id=mid)
        return
    if kind == "cancel":
        telegram.calendar_message(token, chat, "Выбор отменён. /report · /period", [], mid)
        return
    if kind == "report":
        command = f"/report {value:%d.%m.%Y}"
    else:
        first, last = value
        command = f"/period {first:%d.%m.%Y} {last:%d.%m.%Y}"
    # Снимаем клавиатуру до расчёта. Повторное нажатие не дублирует результат.
    telegram.calendar_message(token, chat, f"Выбрано · <code>{command}</code>", [], mid)
    try:
        if kind == "period":
            _send_period(conn, settings, loader, chat, first, last)
        else:
            messages = rich_report(conn, settings, loader, command)
            if messages is None:
                telegram.send_message(token, chat, answer(conn, settings, loader, command))
                return
            for category, text, image in messages:
                pipeline.send_one(settings, category, text, image, chat=chat)
    except Exception:
        log.exception("Не удалось выполнить запрос из календаря")
        telegram.send_message(token, chat, "Не удалось завершить запрос. Если ответа нет, повторите " + command)

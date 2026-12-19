"""Календарь отчётов. Выбор начала хранится в кнопках конкретного сообщения."""
import calendar
import re
from datetime import date, timedelta

MAX_DAYS = 14
MONTHS = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split()
COMMANDS = [
    {"command": "report", "description": "Выбрать дату отчёта в календаре"},
    {"command": "period", "description": "Выбрать период от 1 до 14 дней"},
    {"command": "add", "description": "Добавить участника по @username"},
    {"command": "access", "description": "Заявки, приглашения и отзыв доступа"},
    {"command": "help", "description": "Команды, примеры и доступные даты"},
    {"command": "start", "description": "Начать работу с ПРАЙМ"},
]


def button(label, action="-"):
    return {"text": label, "callback_data": "cal:" + action}


def bounds(settings, first=None):
    low = settings.first_day + timedelta(days=1)
    high = settings.last_report_date
    if first is not None:
        if not low <= first <= high:
            raise ValueError("Дата вне истории")
        return first, min(high, first + timedelta(days=MAX_DAYS - 1))
    return low, high


def view(settings, mode, month=None, first=None):
    low, high = bounds(settings, first)
    month = (month or first or high).replace(day=1)
    if mode not in ("r", "p") or not low.replace(day=1) <= month <= high:
        raise ValueError("Недоступный месяц")
    if first:
        title = (f"<b>Период · 2 из 2</b>\nНачало {first:%d.%m.%Y}. Выберите конец по {high:%d.%m} включительно.")
    elif mode == "p":
        title = "<b>Период · 1 из 2</b>\nВыберите начало периода. Максимум 14 дней."
    else:
        title = "<b>Отчёт за день</b>\nВыберите дату отчёта."
    title += "\nДанные за предыдущий день по UTC."
    state = first.isoformat() if first else "-"
    prev = (month - timedelta(days=1)).replace(day=1)
    nxt = (month + timedelta(days=32)).replace(day=1)

    def nav(label, target):
        if low.replace(day=1) <= target <= high:
            return button(label, f"view:{mode}:{target}:{state}")
        return button("·")

    rows = [[nav("‹", prev), button(f"{MONTHS[month.month-1]} {month.year}"), nav("›", nxt)],
            [button(x) for x in "Пн Вт Ср Чт Пт Сб Вс".split()]]
    for week in calendar.Calendar().monthdatescalendar(month.year, month.month):
        if week[-1] < low or week[0] > high:
            continue
        row = []
        for d in week:
            if d.month != month.month or not low <= d <= high:
                row.append(button("·"))
            elif first:
                row.append(button(f"✓{d.day}" if d == first else str(d.day), f"end:{first}:{d}"))
            else:
                row.append(button(str(d.day), f"pick:{mode}:{d}"))
        rows.append(row)
    if first:
        quick = [button(f"{n} дней", f"end:{first}:{first + timedelta(days=n-1)}")
                 for n in (7, 14) if (high-first).days + 1 >= n]
        if quick:
            rows.append(quick)
        rows.append([nav_start(first), button("Отмена", "cancel")])
    else:
        years = [nav(label, month.replace(year=year))
                 for label, year in [("−1 год", month.year-1), ("+1 год", month.year+1)]]
        rows.append([years[0], button("Отмена", "cancel"), years[1]])
    return title, rows


def nav_start(first):
    return button("Изменить начало", f"view:p:{first.replace(day=1)}:-")


def parse(settings, action):
    """Возвращает экран, окончательный выбор или отказ без расчёта отчёта."""
    if action == "cancel":
        return "cancel", None
    try:
        low, high = bounds(settings)
        if m := re.fullmatch(r"pick:([rp]):([0-9-]{10})", action):
            d = date.fromisoformat(m[2])
            if low <= d <= high:
                if m[1] == "r":
                    return "report", d
                return "view", view(settings, "p", first=d)
        if m := re.fullmatch(r"view:([rp]):([0-9-]{10}):(-|[0-9-]{10})", action):
            first = None if m[3] == "-" else date.fromisoformat(m[3])
            if not first or m[1] == "p":
                return "view", view(settings, m[1], date.fromisoformat(m[2]), first)
        if m := re.fullmatch(r"end:([0-9-]{10}):([0-9-]{10})", action):
            a, b = date.fromisoformat(m[1]), date.fromisoformat(m[2])
            if a <= b <= bounds(settings, a)[1]:
                return "period", (a, b)
    except ValueError:
        pass
    return "ignore", None

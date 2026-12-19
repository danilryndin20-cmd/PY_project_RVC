"""Проверки качества данных за анализируемый день.

Порядок жёсткий: сначала данные, потом бизнес. Если хотя бы одна блокирующая
проверка за день упала (status = fail), бизнес-правила по этому дню не запускаются,
метрики дня помечаются недостоверными, а руководитель получает предупреждение
о данных, а не «выручка упала до нуля».

Семь проверок:

| имя        | что контролирует                                              | при ошибке |
|------------|---------------------------------------------------------------|------------|
| calendar   | есть ли данные за день по календарю (а не по group by)        | fail — день недостоверен; warn — в недельном окне есть пропуск, недельные сравнения недостоверны |
| volume     | объём строк дня относительно медианы того же дня недели       | fail — неполная выгрузка; warn — подозрительный всплеск строк |
| validity   | суммы > 0, известные статусы, платёж ссылается на подписку,   | fail — платежи некорректны; warn — много сессий с концом раньше начала |
|            | сессии не заканчиваются раньше начала                         | |
| reconcile  | сумма по каналам сходится с итогом (нет двойного счёта        | fail — разрез по каналам недостоверен |
|            | и потерянных строк при соединении); итоги считаются в базе    | |
|            | отдельными запросами без соединений                          | |
| duplicates | повторные списания: та же подписка и сумма, меньше 20 минут   | warn — отдельное предупреждение |
| mcc        | код категории из списка проекта; пустой код — отдельно         | warn — проверить разметку операций |
| tariffs    | интервалы цен тарифа не пересекаются на этот день              | warn — join платежей с ценой задвоил бы выручку |
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from math import isnan

from prime.window import Window

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
BLOCKING = ("calendar", "volume", "validity", "reconcile")

# Источники, у которых в обычный день точно есть строки. Обращения в поддержку не включаем:
# они служат свидетелем — «поддержка работала, а платежей нет» значит, что сломалась выгрузка.
CALENDAR_SOURCES = {
    "payments_total": "платежи",
    "tx_count": "транзакции",
    "usage_count": "сессии",
    "subs_started": "оформления подписок",
    "subs_ended": "отмены подписок",
}
# Объём проверяем у потоков без бизнес-всплесков: всплеск отмен — это событие бизнеса,
# его ловит правило аномалий, а не проверка качества.
VOLUME_SOURCES = {"payments_total": "платежей", "tx_count": "транзакций", "usage_count": "сессий"}


@dataclass
class Check:
    name: str
    title: str
    status: str
    value: str = ""
    threshold: str = ""
    message: str = ""
    signature: str | None = None  # для «вечных» проблем: ключ инцидента вместо даты начала
    since: date | None = None     # когда такая проблема началась, если это известно из самих данных


def _fmt_day(d: date) -> str:
    return d.strftime("%d.%m")


def check_calendar(w: Window, day: date) -> Check:
    title = "Данные за все дни на месте"
    missing_today = [name for col, name in CALENDAR_SOURCES.items() if w.has(day) and w.value(col, day) == 0]
    if not w.has(day):
        return Check("calendar", title, FAIL, "день не загружен", "", f"нет данных за {_fmt_day(day)}")
    if missing_today:
        tickets = int(w.value("tickets", day))
        witness = f"; обращения в поддержку при этом есть: {tickets}" if tickets else ""
        return Check(
            "calendar", title, FAIL, f"пусто: {', '.join(missing_today)}", "> 0 строк за день",
            f"За {_fmt_day(day)} нет данных: {', '.join(missing_today)}{witness}. "
            "Это сбой выгрузки, а не падение бизнеса.",
        )
    gaps = []
    for d in w.week(day)[:-1]:
        if w.has(d) and any(w.value(col, d) == 0 for col in CALENDAR_SOURCES):
            gaps.append(d)
    if gaps:
        days = ", ".join(_fmt_day(d) for d in gaps)
        return Check(
            "calendar", title, WARN, f"пропуски в неделе: {days}", "все 7 дней",
            f"В недельном окне нет данных за {days}: недельные сравнения и факторный анализ недостоверны.",
        )
    available = sum(w.has(d) for d in w.week(day))
    return Check("calendar", title, OK, f"{available} из {available} доступных дней", "все дни с начала окна")


def check_volume(w: Window, day: date) -> Check:
    title = "Объём дня в обычных пределах"
    cfg = w.settings.checks
    low, high = cfg["volume_fail_ratio"], cfg["volume_warn_ratio"]
    parts, problems, status = [], [], OK
    for col, name in VOLUME_SOURCES.items():
        v = w.value(col, day)
        base = w.same_weekday(col, day, w.settings.baseline_weeks, positive=True)
        if not v or len(base) < 2:
            continue  # пустой день — забота calendar; без истории сравнивать не с чем
        ratio = v / median(base)
        parts.append(f"{name} {ratio:.0%}")
        if ratio < low:
            status = FAIL
            problems.append(f"{name} {int(v):,} — {ratio:.0%} от обычного ({median(base):,.0f})".replace(",", " "))
        elif ratio > high and status != FAIL:
            status = WARN
            problems.append(f"{name} {int(v):,} — {ratio:.0%} от обычного: возможны задвоенные строки".replace(",", " "))
    if not parts:
        return Check("volume", title, SKIP, "", "", "не с чем сравнить: нет данных или истории")
    message = ""
    if status == FAIL:
        message = f"Неполная выгрузка за {_fmt_day(day)}: " + "; ".join(problems) + ". Метрики дня не считаем достоверными."
    elif status == WARN:
        message = "; ".join(problems)
    return Check("volume", title, status, ", ".join(parts), f"{low:.0%}…{high:.0%} медианы того же дня недели", message)


def check_validity(w: Window, day: date) -> Check:
    title = "Значения корректны"
    if not w.has(day) or w.value("payments_total", day) == 0:
        return Check("validity", title, SKIP)
    bad_amount = int(w.value("bad_amount", day))
    bad_status = int(w.value("bad_status", day))
    orphans = int(w.value("orphan_payments", day))
    usage = w.value("usage_count", day)
    bad_share = w.value("usage_bad", day) / usage if usage else 0.0
    limit = w.settings.checks["bad_sessions_warn_share"]
    value = (f"сумма ≤ 0: {bad_amount}, неизвестный статус: {bad_status}, без подписки: {orphans}, "
             f"сессии с концом раньше начала: {bad_share:.2%}")
    if bad_amount or bad_status or orphans:
        return Check("validity", title, FAIL, value, "0 некорректных платежей",
                     f"За {_fmt_day(day)} есть некорректные платежи: {value}. Выручка дня недостоверна.")
    if bad_share > limit:
        return Check("validity", title, WARN, value, f"сессий с ошибкой ≤ {limit:.0%}",
                     f"Доля сессий, которые закончились раньше начала, {bad_share:.1%} — выше обычного.")
    return Check("validity", title, OK, value, f"0 некорректных платежей, сессий с ошибкой ≤ {limit:.0%}")


def check_reconcile(w: Window, day: date) -> Check:
    title = "Разрез по каналам сходится с итогом"
    if not w.has(day):
        return Check("reconcile", title, SKIP)
    ch = w.channel_day(day)
    problems = []
    # Итоги дня получены в базе отдельными запросами без соединения с clients (source.Q_*_TOTAL),
    # поэтому совпадение с суммой каналов действительно проверяет соединение, а не само себя.
    for col in ("revenue_kop", "payments_ok", "subs_started", "subs_ended", "active_end"):
        total = int(w.value(col, day))
        by_channel = int(ch[col].sum()) if not ch.empty else 0
        if total != by_channel:
            problems.append(f"{col}: итог {total}, по каналам {by_channel}")
    if problems:
        return Check("reconcile", title, FAIL, "; ".join(problems), "точное совпадение",
                     "Сумма по каналам не сходится с итогом: двойной счёт или потерянные строки при соединении.")
    return Check("reconcile", title, OK, f"{len(ch)} каналов, включая «без канала»", "точное совпадение до копейки")


def check_duplicates(w: Window, day: date) -> Check:
    title = "Нет всплеска повторных списаний"
    if not w.has(day):
        return Check("duplicates", title, SKIP)
    v = int(w.value("dup_charges", day))
    history = [w.value("dup_charges", day - timedelta(days=i)) for i in range(1, 29)
               if w.has(day - timedelta(days=i))]
    base = median(history) if history else 0
    limit = max(w.settings.checks["duplicates_min"], w.settings.checks["duplicates_factor"] * base)
    value, threshold = f"{v} (обычно {base:.0f})", f"≤ {limit:.0f}"
    if v > limit:
        return Check("duplicates", title, WARN, value, threshold,
                     f"Повторных списаний за {_fmt_day(day)}: {v}, обычно около {base:.0f}. "
                     "Проверьте платёжный шлюз: клиенты могли заплатить дважды.")
    return Check("duplicates", title, OK, value, threshold)


def check_tariffs(w: Window, day: date) -> Check:
    title = "Цены тарифов не пересекаются"
    t = w.tariffs
    if t.empty:
        return Check("tariffs", title, SKIP, "", "", "справочник тарифов не загружен")
    active = t[(t["valid_from"] <= day) & (t["valid_to"] >= day)]
    overlaps = active.groupby("tariff_id").filter(lambda g: len(g) > 1)
    if overlaps.empty:
        return Check("tariffs", title, OK, "одна цена на тариф", "≤ 1 строки на тариф и дату")
    parts, signature = [], []
    since = max(overlaps["valid_from"])  # пересечение начинается, когда вступила в силу более поздняя цена
    for tariff_id, g in overlaps.groupby("tariff_id"):
        prices = ", ".join(f"{p:.0f} ₽" for p in g["monthly_fee"])
        parts.append(f"тариф {tariff_id}: {prices}")
        signature.append(f"{tariff_id}:" + ",".join(f"{a}…{b}" for a, b in zip(g["valid_from"], g["valid_to"])))
    return Check(
        "tariffs", title, WARN, "; ".join(parts), "≤ 1 строки на тариф и дату",
        f"В справочнике на {_fmt_day(day)} действуют сразу несколько цен ({'; '.join(parts)}). "
        "Соединение платежей с ценой задвоит выручку; в расчётах выручка берётся из payments.amount.",
        signature="|".join(signature), since=since,
    )


# Известная проблема справочника, на наши расчёты не влияет (выручка берётся из payments.amount,
# платежи с ценами мы не соединяем): показываем в сводке и на дашборде, отдельной тревоги не шлём —
# иначе обычный день весной 2026 года выглядел бы как день с предупреждением.
INFO_ONLY = {"tariffs", "mcc"}


def check_mcc(w: Window, day: date) -> Check:
    title = "Коды категорий торговых точек"
    if not w.has(day) or not w.value("tx_count", day):
        return Check("mcc", title, SKIP, message="Нет транзакций за день")
    unknown = w.value("unknown_mcc", day)
    if isnan(unknown):
        return Check("mcc", title, SKIP, message="В кэше нет результата проверки MCC")
    total = int(w.value("tx_count", day))
    empty = w.value("null_mcc", day) if "null_mcc" in w.facts.columns else float("nan")
    if isnan(empty):
        # Кэш до разделения: в одном счётчике и пустые, и неизвестные коды. Уточнит report --refresh.
        bad, detail = unknown, "неизвестный или пустой код, не разделены в старом кэше"
    else:
        bad, detail = unknown + empty, f"неизвестный код: {int(unknown)}, пустой: {int(empty)}"
    value = f"{int(bad)} из {total} ({bad / total:.2%}; {detail})".replace(".", ",")
    return Check("mcc", title, WARN if bad else OK, value, "0 неизвестных и пустых MCC",
                 "Проверить коды перед анализом по категориям" if bad else "")

# Как назвать проблему в предупреждении и что проверить.
PROBLEMS = {
    "calendar": ("пропуск данных", "выгрузку платежей, транзакций и сессий за этот день; после исправления повторите отчёт"),
    "volume": ("неполная выгрузка", "загрузку источника за день: не оборвалась ли она; после исправления повторите отчёт"),
    "validity": ("некорректные значения", "платежи с нулевой суммой, неизвестным статусом или без подписки"),
    "reconcile": ("разрез по каналам не сходится с итогом", "соединение платежей с подписками и клиентами"),
    "duplicates": ("всплеск повторных списаний", "платёжный шлюз и возвраты клиентам, заплатившим дважды"),
    "mcc": ("неизвестные MCC", "сверить категории транзакций со справочником"),
    "tariffs": ("пересечение цен в справочнике тарифов", "справочник tariffs у владельца данных; до исправления не соединять платежи с ценами"),
}

CHECKS = [check_calendar, check_volume, check_validity, check_reconcile, check_duplicates, check_tariffs, check_mcc]
BY_NAME = {f.__name__.removeprefix("check_"): f for f in CHECKS}


def run_checks(w: Window, day: date) -> list[Check]:
    return [check(w, day) for check in CHECKS]


def day_is_reliable(w: Window, day: date) -> bool:
    return all(BY_NAME[name](w, day).status != FAIL for name in BLOCKING)


def week_is_reliable(w: Window, day: date) -> bool:
    # Каскад сравнивает две недели. Пропуски в базе сравнения тоже искажают результат.
    return all(w.reliable(day - timedelta(days=i)) for i in range(14))

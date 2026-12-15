"""Тексты: короткая утренняя сводка для телефона и полный отчёт в Markdown.

Сводка — только главное (~20 строк), в HTML-разметке Telegram (см. markup.py).
Тревоги уходят отдельными сообщениями.
Полный отчёт с таблицами проверок и метрик сохраняется в reports/ и печатается
в консоль по флагу --print: это запасной канал, если на защите нет сети.
"""

from __future__ import annotations

import math
from datetime import timedelta

from prime import checks as quality
from prime.anomalies import WEEKDAYS, Alert, Evaluation
from prime.external import ExternalContext
from prime.factor import Waterfall, main_driver
from prime.markup import esc, italic, plain, table
from prime.metrics import BY_NAME, change
from prime.window import Window


def num(v: float, digits: int = 0) -> str: #преобразует число в удобную для чтения строку
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—" #Проверка отсутствующих значений
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def money(v: float) -> str:
    if v is None or math.isnan(v):
        return "—"
    if abs(v) >= 1e6:
        return f"{num(v / 1e6, 2)} млн ₽"
    return f"{num(v)} ₽"


def signed_money(v: float) -> str: #функция тоже форматирует деньги, но обязательно указывает направление изменения
    sign = "+" if v >= 0 else "−"
    if abs(v) >= 1e6:
        return f"{sign}{num(abs(v) / 1e6, 2)} млн"
    return f"{sign}{num(abs(v) / 1e3, 0)} тыс"


def pct(v: float | None, digits: int = 1) -> str: # преобразует дробь в процентное значение со знаком
    if v is None or math.isnan(v):
        return "—"
    return f"{v:+.{digits}%}".replace(".", ",").replace("-", "−")


def delta(value: float, prev: float, unit: str = "") -> str:
    """Изменение: проценты, а для больших скачков — во сколько раз."""
    if unit == "share":
        if any(x is None or math.isnan(x) for x in (value, prev)):
            return "—"
        return f"{(value - prev) * 100:+.1f}".replace(".", ",").replace("-", "−") + " п.п."
    c = change(value, prev)
    if c is None:
        return "—"
    if c > 2:
        return f"×{value / prev:.1f}".replace(".", ",")
    return pct(c)


def fmt(metric: str, v: float) -> str:
    unit = BY_NAME[metric].unit
    if unit == "rub":
        return money(v)
    if unit == "share":
        return "—" if v is None or math.isnan(v) else f"{v:.2%}".replace(".", ",")
    return num(v)


def _day(d) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m}"


def summary(w: Window, rows: list[dict], results: list[quality.Check], wf: Waterfall,
            week_ok: bool, ctx: ExternalContext, alerts: list[Alert], open_incidents: list[Alert]) -> str:
    """Утренняя сводка в HTML-разметке Telegram.

    Порядок — от важного к деталям: тревоги и качество данных, затем цифры дня
    таблицей, неделя с факторами, рынок. На телефоне главное видно без прокрутки.
    """
    day = w.day
    week = w.week(day)
    m = {(r["period"], r["metric"]): r for r in rows} #преобразуем список в словарь, ключом которого является кортеж из двух значений - день/неделя и метрика 
    reliable = w.reliable(day) # проверяется наличие данных и прохождение необходимых проверок качества
    lines = [
        f"📊 <b>ПРАЙМ · отчёт на {w.report_date:%d.%m.%Y}</b>",
        f"Данные за {_day(day)} (UTC)",
        "",
    ]

    # 1. Статус: тревоги, открытые инциденты, качество данных.
    new = [a for a in alerts if a.kind == "business"] #У нас есть список объектов alerts. Из него мы выбираем только тревоги, относящиеся непосредственно к бизнесу
    if new:
        titles = ", ".join(a.title.lower() for a in new)
        lines.append(f"🚨 <b>Тревога:</b> {esc(titles)} — подробности в следующем сообщении")
    for a in open_incidents: #уже открытые инциденты
        lines.append(f"🔁 Продолжается: {esc(a.title.lower())} (с {_day(a.start)}), повторно не присылаем")
    #делем на три кучи - проблемы, информация, сделанные
    bad = [c for c in results if c.status in (quality.WARN, quality.FAIL) and c.name not in quality.INFO_ONLY]
    info = [c for c in results if c.status in (quality.WARN, quality.FAIL) and c.name in quality.INFO_ONLY]
    done = [c for c in results if c.status != quality.SKIP and c.name not in quality.INFO_ONLY]
    if not bad:
        lines.append(f"✅ Качество данных: {len(done)} из {len(done)} проверок")
    else:
        problems = "; ".join(("⛔ " if c.status == quality.FAIL else "⚠️ ") + quality.PROBLEMS[c.name][0] for c in bad)
        lines.append(f"<b>Качество данных:</b> {len(done) - len(bad)} из {len(done)} проверок в норме — {esc(problems)}")
    for c in info:
        lines.append(f"ℹ️ Справочник: {esc(quality.PROBLEMS[c.name][0])} — на расчёт выручки не влияет")
    if not new and not open_incidents and reliable:
        lines.append("✅ Аномалий нет")
    lines.append("")

    # 2. День: таблица «показатель — значение — изменение к тому же дню неделей раньше».
    if reliable:
        def row(title: str, metric: str) -> tuple[str, str, str]:
            r = m[("day", metric)]
            return title, fmt(metric, r["value"]), delta(r["value"], r["prev_value"], BY_NAME[metric].unit)

        lines += [
            f"<b>День</b> · к {_day(day - timedelta(days=7))}",
            table([
                row("Выручка", "revenue"),
                row("Платежи", "payments_ok"),
                row("Ср. чек", "avg_payment"),
                row("Неуспешные", "failed_share"),
                row("Новые подп.", "subs_started"),
                row("Отмены", "subs_ended"),
                row("Активные", "active_end"),
            ]),
        ]
    else: #Если данные недостоверны
        problems = [c.message for c in results if c.name in quality.BLOCKING and c.status == quality.FAIL] # ТОЛЬКО ТЕ КОТОРЫЕ блокируют
        lines += [
            "⛔ <b>Данные за день недостоверны</b>",
            "Показатели дня не приводим, тревоги по ним не проверялись.",
            *[f"• {esc(p)}" for p in problems], # распаковка списка
        ]
    lines.append("")

    # 3. Неделя: выручка и вклад факторов (цепные подстановки), отток.
    if week_ok:
        rw = m[("week", "revenue")]
        driver, _ = main_driver(wf)#rw-Недельная выручка, driver-Главный фактор изменения выручки, churn-Недельный отток
        churn = m[("week", "churn")]
        lines += [
            f"<b>Неделя</b> {week[0]:%d.%m}–{week[-1]:%d.%m} · к предыдущей",
            f"Выручка <b>{money(rw['value'])}</b> ({delta(rw['value'], rw['prev_value'])})",
            table([(name, signed_money(v) + " ₽") for name, v in wf.steps]),
            f"Главный фактор: {esc(driver.lower())}",
            f"Отток: {fmt('churn', churn['value'])} ({delta(churn['value'], churn['prev_value'], 'share')})",
        ]
    else:
        lines.append("<b>Неделя:</b> в окне есть дни с неполными данными — недельные сравнения не приводим.")

    # 4. Рынок — контекст, а не причина: в тревогах о выручке он приводится для сравнения.
    parts = []
    for item in ctx.items:          #перебираем внешние экономические показатели
        if item.value is None:
            continue
        unit = " ₽" if item.item in ("USD", "CNY", "EUR") else ""
        parts.append(f"{item.item} {num(item.value, 2 if unit else 0)}{unit} ({pct(item.change)})")#мы задаём два знака после запятой для валют и ноль знаков для индекса
    if parts or ctx.errors:
        lines.append("")
    if parts:
        lines.append("🌐 Рынок к прошлой неделе: " + esc(" · ".join(parts)))
    if ctx.errors:
        lines.append(italic("Внешние данные получить не удалось: " + "; ".join(ctx.errors)))
    return "\n".join(lines).strip()


def markdown(w: Window, summary_text: str, alerts: list[Alert], results: list[quality.Check],
             rows: list[dict], evaluations: list[Evaluation], wf: Waterfall, channels) -> str:
    out = [f"# Отчёт ПРАЙМ на {w.report_date:%d.%m.%Y}", "", "```text", plain(summary_text), "```", ""]
    if alerts:
        out += ["## Тревоги", ""]
        for a in alerts:
            out += ["```text", plain(a.text), "```", ""]
    out += ["## Проверки качества данных", "", "| Проверка | Статус | Значение | Порог |", "|---|---|---|---|"]
    for c in results:
        out.append(f"| {c.title} | {c.status} | {c.value} | {c.threshold} |")
    out += ["", "## Метрики", "", "| Метрика | День | Неделей раньше | Неделя | Пред. неделя |", "|---|---:|---:|---:|---:|"]
    by = {(r["period"], r["metric"]): r for r in rows}
    for name, mdef in BY_NAME.items():
        d, wk = by[("day", name)], by[("week", name)]
        out.append(f"| {mdef.title} | {fmt(name, d['value'])} | {fmt(name, d['prev_value'])} | "
                   f"{fmt(name, wk['value'])} | {fmt(name, wk['prev_value'])} |")
    out += ["", f"## Факторный анализ: {wf.title}", "", "| Шаг | ₽ |", "|---|---:|"]
    for step, value in wf.rows():
        out.append(f"| {step} | {num(value)} |")
    out += ["", "### По каналам привлечения (неделя к неделе)", "", "| Канал | Пред. неделя | Неделя | Изменение |", "|---|---:|---:|---:|"]
    for r in channels.to_dict("records"):
        out.append(f"| {r['channel']} | {num(r['prev'])} | {num(r['current'])} | {num(r['delta'])} |")
    out += ["", "## Правила аномалий", "", "| Правило | Статус | Значение | Ожидание | Границы |", "|---|---|---:|---:|---|"]
    for ev in evaluations:
        digits = 4 if ev.rule.metric == "failed_share" else 0
        out.append(f"| {ev.rule.title} | {ev.status} {ev.note} | {num(ev.value, digits)} | {num(ev.expected, digits)} | "
                   f"{num(ev.lower, digits)} … {num(ev.upper, digits)} |")
    return "\n".join(out) + "\n"

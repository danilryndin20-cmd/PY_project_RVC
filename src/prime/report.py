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
from prime.metrics import BY_NAME, change, cohort_churn
from prime.window import Window


def num(v: float, digits: int = 0) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def money(v: float) -> str:
    if v is None or math.isnan(v):
        return "—"
    if abs(v) >= 1e6:
        return f"{num(v / 1e6, 2)} млн ₽"
    return f"{num(v)} ₽"


def signed_money(v: float) -> str:
    sign = "+" if v >= 0 else "−"
    if abs(v) >= 1e6:
        return f"{sign}{num(abs(v) / 1e6, 2)} млн"
    return f"{sign}{num(abs(v) / 1e3, 0)} тыс"


def _signed(text: str) -> str:
    """Русская запись числа со знаком; округлённый ноль — без знака (не «−0,0»)."""
    text = text.replace(".", ",")
    if not any(ch in "123456789" for ch in text):
        return text.lstrip("+-")
    return text.replace("-", "−")


def pct(v: float | None, digits: int = 1) -> str:
    if v is None or math.isnan(v):
        return "—"
    return _signed(f"{v:+.{digits}%}")


def delta(value: float, prev: float, unit: str = "") -> str:
    """Изменение: проценты, а для больших скачков — во сколько раз."""
    if unit == "share":
        if any(x is None or math.isnan(x) for x in (value, prev)):
            return "—"
        return _signed(f"{(value - prev) * 100:+.1f}") + " п.п."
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


def market_lines(ctx: ExternalContext) -> list[str]:
    """Группируем по поставщику. Дата курса и день торгов могут отличаться от даты отчёта."""
    fx = [i for i in ctx.items if not i.is_index and i.value is not None]
    indices = [i for i in ctx.items if i.is_index and i.value is not None]
    count = bool(fx) + bool(indices)
    if not count:
        return []
    label = "2 источника" if count == 2 else "1 источник"
    lines = [f"🌐 <b>Внешние данные · {label}</b>", "Изменение к прошлой неделе"]
    if fx:
        lines.extend(["", "🏦 <b>Банк России</b>"])
        flags = {"USD": "🇺🇸", "CNY": "🇨🇳", "EUR": "🇪🇺"}
        dates = {i.as_of for i in fx}
        for item in fx:
            name = f"{flags.get(item.item, '')} {esc(item.item)}".strip()
            suffix = f" · {item.as_of:%d.%m.%Y}" if len(dates) > 1 and item.as_of else ""
            lines.append(f"{name} — {num(item.value, 2)} ₽ ({pct(item.change)}){suffix}")
        if len(dates) == 1 and fx[0].as_of:
            lines.append(f"📅 Курс на {fx[0].as_of:%d.%m.%Y}")
        lines.append('🔗 <a href="https://www.cbr.ru/currency_base/daily/">Источник — ЦБ РФ</a>')
    if indices:
        lines.extend(["", "📈 <b>Московская биржа</b>"])
        for item in indices:
            lines.append(f"{esc(item.item)} — {num(item.value)} п. ({pct(item.change)})")
            if item.as_of:
                lines.append(f"📅 Закрытие торгов {item.as_of:%d.%m.%Y}")
        lines.append('🔗 <a href="https://www.moex.com/ru/indices">Источник — ПАО Московская Биржа</a>')
    return lines


def summary(w: Window, rows: list[dict], results: list[quality.Check], wf: Waterfall,
            week_ok: bool, ctx: ExternalContext, alerts: list[Alert]) -> str:
    """Утренняя сводка в HTML-разметке Telegram.

    Порядок — от важного к деталям: тревоги и качество данных, затем цифры дня
    таблицей, неделя с факторами, рынок. На телефоне главное видно без прокрутки.

    Текст зависит только от данных на дату отчёта: тревога «новая», если инцидент начался
    в анализируемый день, иначе «продолжается». Состояние очереди Telegram здесь не участвует,
    поэтому отчёт за дату одинаков при любом порядке запусков.
    """
    day = w.day
    week = w.week(day)
    m = {(r["period"], r["metric"]): r for r in rows}
    reliable = w.reliable(day)
    lines = [
        f"📊 <b>ПРАЙМ · отчёт на {w.report_date:%d.%m.%Y}</b>",
        f"Данные за {_day(day)} (UTC)",
        "",
    ]

    # 1. Статус: тревоги, открытые инциденты, качество данных.
    business = [a for a in alerts if a.kind == "business"]
    new = [a for a in business if a.is_new]
    ongoing = [a for a in business if not a.is_new]
    if new:
        titles = ", ".join(a.title.lower() for a in new)
        lines.append(f"🚨 <b>Тревога:</b> {esc(titles)}")
    for a in ongoing:
        lines.append(f"🔁 Продолжается: {esc(a.title.lower())} (с {_day(a.start)})")
    bad = [c for c in results if c.status in (quality.WARN, quality.FAIL) and c.name not in quality.INFO_ONLY]
    info = [c for c in results if c.status in (quality.WARN, quality.FAIL) and c.name in quality.INFO_ONLY]
    done = [c for c in results if c.status != quality.SKIP and c.name not in quality.INFO_ONLY]
    if not bad:
        lines.append(f"✅ Качество данных: {len(done)} из {len(done)} проверок")
    else:
        problems = "; ".join(("⛔ " if c.status == quality.FAIL else "⚠️ ") + quality.PROBLEMS[c.name][0] for c in bad)
        lines.append(f"<b>Качество данных:</b> {len(done) - len(bad)} из {len(done)} проверок в норме — {esc(problems)}")
    for c in results:
        if c.name == "mcc" and c.status == quality.SKIP:
            lines.append(f"ℹ️ MCC: {esc(c.message)}")
    for c in info:
        if c.name == "mcc":
            lines.append(f"ℹ️ Неизвестные MCC: {esc(c.value)}. На выручку подписки не влияют.")
            continue
        lines.append(f"ℹ️ Справочник: {esc(quality.PROBLEMS[c.name][0])} — на расчёт выручки не влияет")
    if not business and reliable:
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
    else:
        problems = [c.message for c in results if c.name in quality.BLOCKING and c.status == quality.FAIL]
        lines += [
            "⛔ <b>Данные за день недостоверны</b>",
            "Показатели дня не приводим, тревоги по ним не проверялись.",
            *[f"• {esc(p)}" for p in problems],
        ]
    lines.append("")

    # 3. Неделя: выручка и вклад факторов (цепные подстановки), отток.
    if week_ok:
        rw = m[("week", "revenue")]
        driver, _ = main_driver(wf)
        churn = m[("week", "churn")]
        lines += [
            f"<b>Неделя</b> {week[0]:%d.%m}–{week[-1]:%d.%m} · к предыдущей",
            f"Выручка <b>{money(rw['value'])}</b> ({delta(rw['value'], rw['prev_value'])})",
            table([(name, signed_money(v) + " ₽") for name, v in wf.steps]),
            f"Главный фактор: {esc(driver.lower())}",
            _churn_line(w, week, churn),
        ]
    else:
        lines.append("<b>Неделя:</b> для сравнения нужны две полные недели. В истории есть пропуски или недостаточно дней.")

    # 4. Рынок — контекст, а не причина: в тревогах о выручке он приводится для сравнения.
    if ctx.items or ctx.errors:
        lines.append("")
    lines.extend(market_lines(ctx))
    if ctx.live:
        lines.extend(esc(f"{i.item} · {i.note}") for i in ctx.items)
    if ctx.errors and ctx.enabled:
        lines.append(italic("Внешние данные получить не удалось или они неполны: " + "; ".join(ctx.errors)))
    elif ctx.errors:
        lines.append(italic("Внешние данные: " + "; ".join(ctx.errors)))
    return "\n".join(lines).strip()


def _churn_line(w: Window, week: list, churn: dict) -> str:
    """Отток недели по С5: из базы на начало недели. Не определён — пишем почему, а не прочерк."""
    if churn["value"] != churn["value"]:
        return f"Отток: не рассчитан — {esc(cohort_churn(w, week)[1])}"
    return f"Отток: {fmt('churn', churn['value'])} ({delta(churn['value'], churn['prev_value'], 'share')})"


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
    if all(r.get("reliable", True) for r in rows if r["period"] == "week"):
        out += ["", f"## Факторный анализ: {wf.title}", "", "| Шаг | ₽ |", "|---|---:|"]
        for step, value in wf.rows():
            out.append(f"| {step} | {num(value)} |")
        out += ["", "### По каналам привлечения (неделя к неделе)", "", "| Канал | Пред. неделя | Неделя | Изменение |", "|---|---:|---:|---:|"]
        for r in channels.to_dict("records"):
            out.append(f"| {r['channel']} | {num(r['prev'])} | {num(r['current'])} | {num(r['delta'])} |")
    else:
        out += ["", "Факторный анализ пропущен. Для сравнения нужны две полные недели."]
    out += ["", "## Правила аномалий", "", "| Правило | Статус | Значение | Ожидание | Границы |", "|---|---|---:|---:|---|"]
    for ev in evaluations:
        digits = 4 if ev.rule.metric == "failed_share" else 0
        out.append(f"| {ev.rule.title} | {ev.status} {ev.note} | {num(ev.value, digits)} | {num(ev.expected, digits)} | "
                   f"{num(ev.lower, digits)} … {num(ev.upper, digits)} |")
    return "\n".join(out) + "\n"

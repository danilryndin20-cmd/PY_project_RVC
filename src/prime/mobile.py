"""Компактные представления Telegram. Полный отчёт для консоли остаётся в report."""
from datetime import timedelta

from prime import checks, report
from prime.factor import main_driver
from prime.markup import esc
from prime.metrics import BY_NAME


def page(result, tab="s"):
    w = result.window
    d = w.day
    lines = [f"<b>ПРАЙМ · отчёт на {w.report_date:%d.%m.%Y}</b>", f"За {d:%d.%m.%Y} · UTC", ""]
    if tab == "m":
        lines.extend(report.market_lines(result.ctx) or ["Нет рыночных данных."])
        if result.ctx.errors:
            lines.append("⚠️ " + esc("; ".join(result.ctx.errors)[:600]))
        return "\n".join(lines)

    metrics = {(r["period"], r["metric"]): r for r in result.rows}

    def line(title, key, period="day"):
        r = metrics[period, key]
        value = report.fmt(key, r["value"])
        change = report.delta(r["value"], r["prev_value"], BY_NAME[key].unit)
        if key == "revenue":
            value = f"<b>{value}</b>"
        return f"{title} {value} ({change})"

    problems = [c for c in result.checks if c.status in (checks.FAIL, checks.WARN)]
    if not w.reliable(d):
        lines += ["⚠️ <b>Неполные данные за день</b>",
                  *[esc(c.message) for c in problems if c.name in checks.BLOCKING],
                  "Проверьте выгрузку и повторите расчёт. Снижение продаж не подтверждено."]
    else:
        if tab == "s":
            for a in result.alerts:
                if a.kind == "business":
                    status = "🔴 " if a.is_new else "🟠 "
                    since = "" if a.is_new else f" с {a.start:%d.%m}"
                    lines.append(f"{status}<b>{esc(a.title)}{since}</b>")
            if any(c.name not in checks.INFO_ONLY for c in problems):
                lines.append("⚠️ Есть замечания к данным · см. «Детали»")
            elif not any(a.kind == "business" for a in result.alerts):
                lines.append("🟢 <b>Показатели в норме</b>")
            for e in result.evaluations:
                if e.fired and e.rule.metric == "subs_ended":
                    lines.append(f"Отменили {report.num(e.value)} подписок. Обычно около {report.num(e.expected)}.")
            lines.append("")
        lines += [f"<b>День</b> · к {d - timedelta(days=7):%d.%m}",
                  line("Выручка", "revenue"), line("Платежи", "payments_ok")]
        if tab == "d":
            lines += [line("Средний чек", "avg_payment"), line("Неуспешные", "failed_share"),
                      "", "<b>Подписки</b>", line("Оформления", "subs_started"), line("Отмены", "subs_ended")]
        lines.append(line("Активные подписки", "active_end"))
    if tab == "d":
        done = [c for c in result.checks if c.status != checks.SKIP and c.name not in checks.INFO_ONLY]
        ok = sum(c not in problems for c in done)
        lines += ["", f"<b>Проверки данных · {ok} из {len(done)}</b>"]
        lines += [esc(c.message) for c in problems if c.name not in checks.BLOCKING or w.reliable(d)]
        if result.week_ok:
            lines += ["", "<b>Вклад в выручку за неделю</b>"]
            lines += [f"{esc(name)}  {report.signed_money(value)} ₽" for name, value in result.waterfall.steps]
    elif result.week_ok:
        week = w.week(d)
        name, amount = main_driver(result.waterfall)
        lines += ["", f"<b>Неделя</b> · {week[0]:%d.%m}–{d:%d.%m} к предыдущей",
                  line("Выручка", "revenue", "week"), report._churn_line(w, week, metrics["week", "churn"]),
                  "", f"Главный фактор — {esc(name.lower())} ({report.signed_money(amount)} ₽)."]
    else:
        lines += ["", "Для сравнения нужны две полные недели."]
    if tab == "s" and result.ctx.enabled and result.ctx.errors:
        lines.append("⚠️ Рыночные данные неполны · см. «ЦБ и MOEX»")
    return "\n".join(lines)


def alert_text(result, alert):
    """В мобильной подписи доля всех отмен, в полном отчёте — вклад в отклонение."""
    ev = next((e for e in result.evaluations if e.rule.name == alert.name and e.fired), None)
    if (not ev or ev.rule.metric != "subs_ended" or not ev.expected
            or not ev.value > ev.expected or not alert.is_new):
        return alert.text
    from prime.anomalies import _channel_excess

    rows = _channel_excess(result.window, "subs_ended", ev.day)
    if not rows:
        return alert.text
    channel, count, _, _ = max(rows, key=lambda row: row[1])
    return (f"🔴 <b>Рост отмен · {ev.day:%d.%m}</b>\n"
            f"Отменили {report.num(ev.value)} подписок. Это в {report.num(ev.value / ev.expected, 1)} раза "
            f"больше обычного для этого дня недели.\n\n"
            f"<b>{report.num(count / ev.value * 100, 1)}% отмен</b> пришлось на канал "
            f"{esc(channel)} — {report.num(count)} из {report.num(ev.value)}.\n\n"
            f"<b>Что проверить</b>\n{esc(ev.rule.hint).capitalize()}.")

"""Поиск аномалий и инциденты.

Ожидаемое значение — медиана того же дня недели за `baseline_weeks` прошлых недель
(только дни, прошедшие проверки качества). Разброс — MAD за те же дни, умноженный
на 1,4826, чтобы для нормального шума он был сопоставим со стандартным отклонением.

    граница = медиана ± max(k · 1,4826 · MAD, min_rel · медиана, min_abs)

Три слагаемых в max: k·MAD — «необычно для этого показателя», min_rel — «заметно для бизнеса»
(иначе при очень ровном ряде тревожили бы копеечные колебания), min_abs — защита от
малых чисел. Пороги подобраны прогоном backfill по всей истории (см. README).

Повторы. Инцидент — это подряд идущие дни, в которые правило срабатывает; он закрыт,
если правило молчит `close_after_days` дней подряд. Ключ инцидента — (правило, день начала),
он вычисляется из истории детерминированно, поэтому одинаков при любом порядке запусков.
Сообщение по ключу уходит один раз: повторный отчёт за тот же или следующий день его не дублирует.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Callable

import numpy as np

from prime import checks as quality
from prime.config import Rule
from prime.external import ExternalContext
from prime.factor import day_pq, main_driver
from prime.markup import esc
from prime.window import Window

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


@dataclass
class Evaluation:
    rule: Rule
    day: date
    value: float
    expected: float
    lower: float
    upper: float
    n_base: int
    fired: bool
    status: str  # fired | normal | skipped
    note: str = ""


@dataclass
class Alert:
    key: str
    kind: str          # business | data
    name: str          # правило или проверка
    title: str
    start: date
    is_new: bool       # началось именно в анализируемый день
    text: str


def evaluate(w: Window, rule: Rule, day: date) -> Evaluation:
    nan = float("nan")
    if not w.reliable(day):
        return Evaluation(rule, day, w.value(rule.metric, day), nan, nan, nan, 0, False, "skipped",
                          "данные дня не прошли проверки качества")
    value = w.value(rule.metric, day)
    base = w.same_weekday(rule.metric, day, w.settings.baseline_weeks, only_reliable=True)
    if np.isnan(value) or len(base) < 2:
        return Evaluation(rule, day, value, nan, nan, nan, len(base), False, "skipped", "мало истории для порога")
    med = median(base)
    mad = median(abs(b - med) for b in base)
    width = max(rule.k * 1.4826 * mad, rule.min_rel * abs(med), rule.min_abs)
    lower, upper = med - width, med + width
    fired = (rule.direction in ("up", "both") and value > upper) or (
        rule.direction in ("down", "both") and value < lower
    )
    return Evaluation(rule, day, value, med, lower, upper, len(base), fired, "fired" if fired else "normal")


def incident_start(w: Window, fires: Callable[[date], bool], day: date, skip: Callable[[date], bool]) -> date:
    """День начала инцидента, который продолжается в `day` (правило в `day` сработало).

    Идём назад, пока правило срабатывает; дни, по которым судить нельзя (`skip`),
    перешагиваем; `close_after_days` спокойных дней подряд — инцидент начался позже.
    """
    close_after = w.settings.close_after_days
    limit = w.first + timedelta(days=7 * w.settings.baseline_weeks)
    start, quiet, d = day, 0, day - timedelta(days=1)
    while d >= limit:
        if not skip(d):
            if fires(d):
                start, quiet = d, 0
            else:
                quiet += 1
                if quiet >= close_after:
                    break
        d -= timedelta(days=1)
    return start


# ------------------------------------------------------------------- тексты

def _n(v: float, digits: int = 0) -> str:
    text = f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")
    return text


def _pct(v: float, digits: int = 1, sign: bool = True) -> str:
    return f"{v:{'+' if sign else ''}.{digits}%}".replace(".", ",").replace("-", "−")


def _rub(v: float) -> str:
    """Изменение в рублях со знаком: +290 тыс ₽, −1,2 млн ₽."""
    sign = "+" if v >= 0 else "−"
    v = abs(v)
    if v >= 1e6:
        return f"{sign}{_n(v / 1e6, 1)} млн ₽"
    if v >= 1e3:
        return f"{sign}{_n(v / 1e3)} тыс ₽"
    return f"{sign}{_n(v)} ₽"


def _value(metric: str, v: float) -> str:
    if metric == "failed_share":
        return _pct(v, sign=False)
    if metric == "revenue":
        return f"{_n(v)} ₽"
    return _n(v)


def _day(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m}"


def _channel_excess(w: Window, column: str, day: date) -> list[tuple[str, float, float, float]]:
    """Вклад каналов в отклонение: (канал, значение, обычное, избыток)."""
    today = w.channel_day(day)[column] if not w.channel_day(day).empty else None
    if today is None:
        return []
    rows = []
    for channel, value in today.items():
        base = []
        for i in range(1, w.settings.baseline_weeks + 1):
            d = day - timedelta(days=7 * i)
            if w.has(d) and w.reliable(d):
                cd = w.channel_day(d)
                base.append(float(cd[column].get(channel, 0)))
        usual = median(base) if base else 0.0
        rows.append((channel, float(value), usual, float(value) - usual))
    return rows


def _explain_channels(w: Window, ev: Evaluation, column: str) -> str:
    rows = _channel_excess(w, column, ev.day)
    total = ev.value - ev.expected
    if not rows or total == 0:
        return ""
    sign = 1 if total > 0 else -1
    contributing = sorted((r for r in rows if r[3] * sign > 0), key=lambda r: (-abs(r[3]), r[0]))
    # Показываем каналы с заметным вкладом (от 5 %), но хотя бы один.
    contributing = [r for i, r in enumerate(contributing) if i == 0 or r[3] / total >= 0.05]
    parts = []
    for channel, value, usual, excess in contributing[:3]:
        share = excess / total
        parts.append(f"{channel} — {_pct(share, 0, sign=False)} отклонения ({_n(value)} при обычных ~{_n(usual)})")
    return "; ".join(parts) + "."


def _price_changes(w: Window) -> list[str]:
    """Цены из справочника, вступившие в силу между днём сравнения (D−7) и анализируемым днём."""
    t = w.tariffs
    if t is None or t.empty:
        return []
    new = t[(t["valid_from"] > w.day - timedelta(days=7)) & (t["valid_from"] <= w.day)]
    return [f"{row.tariff_name} {row.monthly_fee:.0f} ₽ с {_day(row.valid_from)}"
            for row in new.sort_values(["valid_from", "tariff_id"]).itertuples()]


def _explain_price(w: Window) -> list[str]:
    """Средний платёж меняется и от цен, и от состава тарифов (Проект 1): цену подтверждаем справочником."""
    changes = _price_changes(w)
    if changes:
        return ["<b>Главный фактор</b> — средний платёж. В справочнике тарифов за эту неделю вступили "
                f"новые цены: {esc('; '.join(changes))}.",
                "Часть изменения может дать и состав тарифов: сравните доли тарифов в платежах."]
    return ["<b>Главный фактор</b> — средний платёж. Цены в справочнике тарифов за неделю не менялись: "
            "средний платёж мог сдвинуться из-за состава тарифов (доли дорогого тарифа) или скидок. "
            "Сравните доли тарифов в платежах."]


def _ended_share(w: Window, day: date) -> float:
    """Все отмены дня (вход правила) относительно активных на начало дня."""
    active = w.value("active_end", day - timedelta(days=1))
    return w.value("subs_ended", day) / active if active and active == active else float("nan")


def _explain_base(w: Window, ev: Evaluation) -> list[str]:
    """Рост числа отмен сравниваем с размером базы (разбор ревью, шаг 3).

    Берём все отмены — ту же величину, что проверяет правило. Отток по С5 (без отмен подписок,
    оформленных в тот же день) — в сводке за неделю.
    """
    share = _ended_share(w, ev.day)
    if share != share:
        return []
    base = [_ended_share(w, d) for d in (ev.day - timedelta(days=7 * i)
                                         for i in range(1, w.settings.baseline_weeks + 1))
            if w.has(d) and w.reliable(d)]
    base = [v for v in base if v == v]
    usual = f" (обычно ~{_pct(median(base), 2, sign=False)})" if base else ""
    active = w.value("active_end", ev.day - timedelta(days=1))
    return [f"<b>Относительно базы:</b> отмены за день — {_pct(share, 2, sign=False)} "
            f"от {_n(active)} активных на начало дня{usual}."]


def _explain_revenue(w: Window, ev: Evaluation, ctx: ExternalContext) -> list[str]:
    """Строки объяснения тревоги о выручке (уже в HTML)."""
    wf = day_pq(w)
    lines = []
    if wf.base and w.reliable(w.day - timedelta(days=7)):
        q = dict(wf.steps)
        driver, _ = main_driver(wf)
        lines.append(
            f"<b>Разложение</b> к {_day(w.day - timedelta(days=7))}: {_pct(wf.total_change / wf.base)} = "
            f"число платежей {_rub(q['Число платежей'])}, средний платёж {_rub(q['Средний платёж'])}"
        )
        if driver == "Средний платёж":
            lines += _explain_price(w)
        else:
            lines.append("<b>Главный фактор</b> — число платежей: проверьте отмены подписок и долю неуспешных платежей.")
    # Связь с открытым инцидентом по отменам за последние две недели.
    rule = next((r for r in w.settings.rules if r.metric == "subs_ended"), None)
    if rule:
        for i in range(0, 15):
            d = ev.day - timedelta(days=i)
            if d >= w.first and evaluate(w, rule, d).fired:
                lines.append(f"<b>Возможная причина:</b> всплеск отмен подписок {_day(d)} — "
                             "ушедшие подписки больше не платят.")
                break
    if ctx.ok:
        market = ", ".join(f"{i.item} {_pct(i.change)}" for i in ctx.items if i.change is not None)
        lines.append(f"Рынок за неделю: {esc(market)}.")
    return lines


def _size(ratio: float, direction: str) -> str:
    """«в 55,6 раза выше обычного» или «на 18,0% выше обычного»."""
    if ratio >= 2:
        return f"в {_n(ratio, 1)} раза выше обычного"
    if 0 < ratio <= 0.5:
        return f"в {_n(1 / ratio, 1)} раза ниже обычного"
    return f"на {_pct(abs(ratio - 1), sign=False)} {direction} обычного"


def business_alert_text(w: Window, ev: Evaluation, start: date, ctx: ExternalContext) -> str:
    """Тревога в HTML: что изменилось, насколько, с чем связано, что проверить."""
    rule = ev.rule
    direction = "выше" if ev.value > ev.expected else "ниже"
    edge = ev.upper if ev.value > ev.expected else ev.lower
    ratio = ev.value / ev.expected if ev.expected else float("nan")
    size = _size(ratio, direction) if ratio == ratio and ratio > 0 else f"{direction} обычного"
    lines = [
        f"🚨 <b>{esc(rule.title)}</b>",
        f"{_day(ev.day)}: <b>{_value(rule.metric, ev.value)}</b> — {size}",
        f"Обычно ~{_value(rule.metric, ev.expected)} (медиана {ev.n_base} прошлых {WEEKDAYS[ev.day.weekday()]}), "
        f"граница тревоги {_value(rule.metric, edge)}.",
    ]
    if start < ev.day:
        lines.append(f"🔁 Инцидент начался {_day(start)} и продолжается.")
    lines.append("")
    if rule.metric in ("subs_ended", "subs_started"):
        explanation = _explain_channels(w, ev, rule.metric)
        if explanation:
            lines.append(f"<b>С чем связано:</b> {esc(explanation)}")
        if rule.metric == "subs_ended":
            lines += _explain_base(w, ev)
    elif rule.metric == "revenue":
        lines += _explain_revenue(w, ev, ctx)
    lines.append(f"<b>Что проверить:</b> {esc(rule.hint)}.")
    return "\n".join(lines)


def data_alert_text(check: quality.Check, day: date, start: date) -> str:
    icon = "🛑" if check.status == quality.FAIL else "⚠️"
    problem, hint = quality.PROBLEMS[check.name]
    lines = [f"{icon} <b>Качество данных: {esc(problem)}</b>", esc(check.message or check.value)]
    if start < day:
        lines.append(f"🔁 Проблема держится с {_day(start)}.")
    if check.name in quality.BLOCKING and check.status == quality.FAIL:
        lines.append("Бизнес-метрики за день помечены как недостоверные, тревоги по ним не проверялись.")
    lines.append(f"<b>Что проверить:</b> {esc(hint)}.")
    return "\n".join(lines)


# ------------------------------------------------------------------ сборка

def history(w: Window, rule: Rule, day: date, days: int = 35) -> list[Evaluation]:
    """Оценки правила за последние `days` дней до `day` включительно — для графика к тревоге."""
    return [evaluate(w, rule, day - timedelta(days=i)) for i in range(days - 1, -1, -1)
            if day - timedelta(days=i) >= w.first]


def evaluate_all(w: Window) -> list[Evaluation]:
    return [evaluate(w, rule, w.day) for rule in w.settings.rules]


def business_alerts(w: Window, evaluations: list[Evaluation], ctx: ExternalContext) -> list[Alert]:
    alerts = []
    for ev in evaluations:
        if not ev.fired:
            continue
        rule = ev.rule
        start = incident_start(
            w,
            fires=lambda d, r=rule: evaluate(w, r, d).fired,
            day=ev.day,
            skip=lambda d: not w.reliable(d),
        )
        alerts.append(Alert(
            key=f"alert:{rule.name}:{start.isoformat()}", kind="business", name=rule.name,
            title=rule.title, start=start, is_new=start == ev.day,
            text=business_alert_text(w, ev, start, ctx),
        ))
    return alerts


def data_alerts(w: Window, results: list[quality.Check]) -> list[Alert]:
    alerts = []
    for check in results:
        if check.status not in (quality.WARN, quality.FAIL) or check.name in quality.INFO_ONLY:
            continue
        fn = quality.BY_NAME[check.name]
        if check.signature:
            start = check.since or w.day
            key = f"data:{check.name}:{check.signature}"
        else:
            start = incident_start(
                w,
                fires=lambda d, f=fn: f(w, d).status in (quality.WARN, quality.FAIL),
                day=w.day,
                skip=lambda d: not w.has(d),
            )
            key = f"data:{check.name}:{start.isoformat()}"
        alerts.append(Alert(
            key=key, kind="data", name=check.name, title=quality.PROBLEMS[check.name][0], start=start,
            is_new=start == w.day, text=data_alert_text(check, w.day, start),
        ))
    return alerts
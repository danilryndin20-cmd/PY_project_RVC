"""Витрина метрик за день и за неделю.

Зерно — календарный день по UTC. День сравниваем с тем же днем неделей раньше
(так сравнение не зависит от недельного цикла; в учебной истории он слабый, < 2 %), неделю — с предыдущей неделей.

| метрика       | определение                                                         |
|---------------|---------------------------------------------------------------------|
| revenue       | сумма amount по платежам со статусом success, ₽                     |
| payments_ok   | число успешных платежей                                             |
| avg_payment   | revenue / payments_ok, ₽                                            |
| failed_share  | платежи failed / все попытки оплаты                                 |
| subs_started  | подписок оформлено (started_at в периоде)                           |
| subs_ended    | подписок отменено (ended_at в периоде)                              |
| active_end    | подписок, действующих на конец периода                              |
| churn         | отмены из базы на начало периода / эта база (С5)                    |
Отток по С5: база — подписки, действующие на начало периода S (started_at < S и ended_at пуст
или ≥ S); в числителе — те из них, что закончились до конца периода. Отмены подписок, оформленных
внутри периода, в числитель не входят (их нет в базе). Все отмены (subs_ended) — отдельная метрика
нагрузки и вход правила аномалий.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np

from prime.window import Window, new_cancellations


@dataclass(frozen=True)
class MetricDef:
    name: str
    title: str
    unit: str  # rub | count | share


METRICS = [
    MetricDef("revenue", "Выручка", "rub"),
    MetricDef("payments_ok", "Успешных платежей", "count"),
    MetricDef("avg_payment", "Средний платёж", "rub"),
    MetricDef("failed_share", "Доля неуспешных платежей", "share"),
    MetricDef("subs_started", "Новых подписок", "count"),
    MetricDef("subs_ended", "Отмен подписок", "count"),
    MetricDef("active_end", "Активных подписок на конец", "count"),
    MetricDef("churn", "Отток", "share"),
]
BY_NAME = {m.name: m for m in METRICS}


def period_values(w: Window, days: list[date]) -> dict[str, float]:
    """Метрики за набор дней (день или неделя) из фактов окна."""
    f = w.facts.loc[[d for d in days if d in w.facts.index]]
    if f.empty or f["payments_total"].isna().all():
        return {m.name: np.nan for m in METRICS}
    revenue = f["revenue_kop"].sum() / 100
    payments_ok = f["payments_ok"].sum()
    total = f["payments_total"].sum()
    return {
        "revenue": revenue,
        "payments_ok": payments_ok,
        "avg_payment": revenue / payments_ok if payments_ok else np.nan,
        "failed_share": f["payments_failed"].sum() / total if total else np.nan,
        "subs_started": f["subs_started"].sum(),
        "subs_ended": f["subs_ended"].sum(),
        "active_end": w.value("active_end", days[-1]),
        "churn": cohort_churn(w, days)[0],
    }

def cohort_churn(w: Window, days: list[date]) -> tuple[float, str]:
    """Отток за период по С5 и причина, если он не определён.

    База — активные на конец дня перед периодом. Она должна быть загружена и пройти проверки
    качества: база из дня со сбоем выгрузки дала бы недостоверный отток.
    """
    before = days[0] - timedelta(days=1)
    base = w.value("active_end", before)
    if not w.has(before) or np.isnan(base) or base <= 0:
        return np.nan, "нет базы на начало периода"
    if not w.reliable(before):
        return np.nan, f"база на начало периода ({before:%d.%m}) из дня, не прошедшего проверки"
    if any(not w.has(d) for d in days):
        return np.nan, "в периоде есть незагруженные дни"
    new = new_cancellations(w.facts, days)
    if np.isnan(new):
        return np.nan, "в кэше нет срока жизни отмен; обновите кэш (report --refresh)"
    ended = w.facts.reindex(days)["subs_ended"].sum()
    return (ended - new) / base, ""

def build(w: Window) -> list[dict]:
    """Строки витрины: (period, metric, value, prev_value)."""
    day = w.day
    rows = []
    current, previous = period_values(w, [day]), period_values(w, [day - timedelta(days=7)])
    for m in METRICS:
        rows.append({"period": "day", "metric": m.name, "value": current[m.name], "prev_value": previous[m.name]})
    week, prev_week = w.week(day), w.week(day - timedelta(days=7))
    current, previous = period_values(w, week), period_values(w, prev_week)
    for m in METRICS:
        rows.append({"period": "week", "metric": m.name, "value": current[m.name], "prev_value": previous[m.name]})
    return rows


def change(value: float, prev: float) -> float | None:
    if value is None or prev is None or np.isnan(value) or np.isnan(prev) or prev == 0:
        return None
    return value / prev - 1

"""Факторный анализ выручки: последние 7 дней против предыдущих 7.

Модель (тема 06):

    Выручка = A × F × P
    A — активные подписки (среднее на конец дня за неделю)
    F — успешных платежей на одну активную подписку за неделю
    P — средний успешный платёж, ₽

Разложение цепными подстановками в порядке A → F → P:

    эффект A = (A1 − A0) · F0 · P0
    эффект F =  A1 · (F1 − F0) · P0
    эффект P =  A1 · F1 · (P1 − P0)

Сумма трёх эффектов в точности равна изменению выручки (проверяется в тестах).
Порядок подстановок влияет на величину эффектов: сначала количественный фактор
(база подписок), потом интенсивность, потом цена — стандартный порядок из С6.

Второй разрез — изменение выручки по каналам привлечения владельца подписки
(пустой канал — отдельная категория «без канала», иначе сумма не сойдётся).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from prime.window import Window


@dataclass
class Waterfall:
    title: str
    base_label: str
    base: float
    steps: list[tuple[str, float]]  # (фактор, вклад в изменение, ₽)
    current: float

    @property
    def total_change(self) -> float:
        return self.current - self.base

    def rows(self) -> list[tuple[str, float]]:
        return [(self.base_label, self.base), *self.steps, ("Итого", self.current)]


def _abc(w: Window, days: list[date]) -> tuple[float, float, float, float]:
    f = w.facts.reindex(days)
    revenue = f["revenue_kop"].sum() / 100
    payments = f["payments_ok"].sum()
    a = f["active_end"].mean()
    freq = payments / a if a else 0.0
    price = revenue / payments if payments else 0.0
    return revenue, a, freq, price


def week_abc(w: Window) -> Waterfall:
    now_days, prev_days = w.week(w.day), w.week(w.day - timedelta(days=7))
    r0, a0, f0, p0 = _abc(w, prev_days)
    r1, a1, f1, p1 = _abc(w, now_days)
    steps = [
        ("Активные подписки", (a1 - a0) * f0 * p0),
        ("Платежей на подписку", a1 * (f1 - f0) * p0),
        ("Средний платёж", a1 * f1 * (p1 - p0)),
    ]
    return Waterfall(
        f"Выручка {now_days[0]:%d.%m}–{now_days[-1]:%d.%m} против {prev_days[0]:%d.%m}–{prev_days[-1]:%d.%m}",
        "Прошлая неделя", r0, steps, r1,
    )


def day_pq(w: Window) -> Waterfall:
    """Выручка дня = платежи × средний платёж, против того же дня неделей раньше."""
    day, prev = w.day, w.day - timedelta(days=7)
    q0, q1 = w.value("payments_ok", prev), w.value("payments_ok", day)
    r0, r1 = w.value("revenue", prev), w.value("revenue", day)
    p0 = r0 / q0 if q0 else 0.0
    p1 = r1 / q1 if q1 else 0.0
    return Waterfall(
        f"Выручка {day:%d.%m} против {prev:%d.%m}", "Неделей раньше", r0,
        [("Число платежей", (q1 - q0) * p0), ("Средний платёж", q1 * (p1 - p0))], r1,
    )


def week_channels(w: Window) -> pd.DataFrame:
    """Изменение недельной выручки по каналам: channel, prev, current, delta (₽)."""
    now_days, prev_days = set(w.week(w.day)), set(w.week(w.day - timedelta(days=7)))
    ch = w.channels
    cur = ch[ch["day"].isin(now_days)].groupby("channel")["revenue_kop"].sum() / 100
    prev = ch[ch["day"].isin(prev_days)].groupby("channel")["revenue_kop"].sum() / 100
    out = pd.DataFrame({"prev": prev, "current": cur}).fillna(0.0)
    out["delta"] = out["current"] - out["prev"]
    # При равных изменениях порядок задаёт название канала.
    out = out.sort_index()
    return out.sort_values("delta", key=abs, ascending=False, kind="stable").reset_index(names="channel")


def main_driver(wf: Waterfall) -> tuple[str, float]:
    """Фактор с наибольшим по модулю вкладом."""
    return max(wf.steps, key=lambda s: abs(s[1]))

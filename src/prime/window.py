"""Окно истории, на котором считается отчёт: факты по дням, каналы, тарифы.

Отчёт за дату D описывает день X = D − 1 и неделю X−6…X. В окно попадают только
дни не позже X — всё, что случилось после, отчёту за D неизвестно.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

from prime.config import Settings

def new_cancellations(facts: pd.DataFrame, days: list[date]) -> float:
    """Отмены за дни периода у подписок, оформленных в этом же периоде (С5: их нет в базе на начало).

    На j-й день периода (j = 0, 1, …) подписка оформлена внутри периода, если её срок жизни
    в календарных днях UTC не больше j: на первом дне — только ends_age0, на втором — 0 и 1, и т. д.
    Отмена раньше оформления (ends_invalid) тоже не из начальной базы. Срок жизни хранится до 6 дней,
    поэтому период — не длиннее недели. Нет данных о сроке хотя бы за один день — NaN, а не ноль.
    """
    if len(days) > 7:
        raise ValueError("срок жизни отмен хранится до 6 дней: период не длиннее недели")
    f = facts.reindex(days)
    if any(c not in f.columns for c in AGE_COLUMNS) or f[AGE_COLUMNS].isna().any().any():
        return float("nan")
    return float(sum(f.at[d, "ends_invalid"] + sum(f.at[d, f"ends_age{k}"] for k in range(j + 1))
                     for j, d in enumerate(days)))



AGE_COLUMNS = ["ends_invalid", *(f"ends_age{k}" for k in range(7))]


def new_cancellations(facts: pd.DataFrame, days: list[date]) -> float:
    """Отмены за дни периода у подписок, оформленных в этом же периоде (С5: их нет в базе на начало).

    На j-й день периода (j = 0, 1, …) подписка оформлена внутри периода, если её срок жизни
    в календарных днях UTC не больше j: на первом дне — только ends_age0, на втором — 0 и 1, и т. д.
    Отмена раньше оформления (ends_invalid) тоже не из начальной базы. Срок жизни хранится до 6 дней,
    поэтому период — не длиннее недели. Нет данных о сроке хотя бы за один день — NaN, а не ноль.
    """
    if len(days) > 7:
        raise ValueError("срок жизни отмен хранится до 6 дней: период не длиннее недели")
    f = facts.reindex(days)
    if any(c not in f.columns for c in AGE_COLUMNS) or f[AGE_COLUMNS].isna().any().any():
        return float("nan")
    return float(sum(f.at[d, "ends_invalid"] + sum(f.at[d, f"ends_age{k}"] for k in range(j + 1))
                     for j, d in enumerate(days)))


def daily_metrics(facts: pd.DataFrame) -> pd.DataFrame:
    """Бизнес-метрики по дням из фактов. Зерно — календарный день UTC."""
    m = pd.DataFrame(index=facts.index)
    m["revenue"] = facts["revenue_kop"] / 100
    m["payments_ok"] = facts["payments_ok"]
    m["avg_payment"] = m["revenue"] / facts["payments_ok"].replace(0, np.nan)
    m["failed_share"] = facts["payments_failed"] / facts["payments_total"].replace(0, np.nan)
    m["subs_started"] = facts["subs_started"]
    m["subs_ended"] = facts["subs_ended"]
    m["active_end"] = facts["active_end"]
    # Знаменатель — активные на конец предыдущего КАЛЕНДАРНОГО дня. Не shift(1): в хранилище
    # бывают разрывы, и сдвиг на строку взял бы день месячной давности.
    previous = [d - timedelta(days=1) for d in facts.index]
    active_before = facts["active_end"].reindex(previous).to_numpy(dtype="float64", copy=True)
    active_before[active_before == 0] = np.nan
    # Отток за день по С5: отмены из базы на начало дня — без отменённых в день оформления.
    # Все отмены (subs_ended) остаются отдельной метрикой и входом правила аномалий.
    if all(c in facts.columns for c in AGE_COLUMNS):
        new = (facts["ends_age0"] + facts["ends_invalid"]).to_numpy(dtype="float64")  # NaN, если срок не загружен
    else:
        new = np.full(len(facts), np.nan)
    m["churn"] = (facts["subs_ended"].to_numpy(dtype="float64") - new) / active_before
    return m


@dataclass
class Window:
    settings: Settings
    report_date: date
    facts: pd.DataFrame        # индекс — календарь дней до X включительно
    channels: pd.DataFrame     # day, channel, ...
    tariffs: pd.DataFrame
    metrics: pd.DataFrame = field(init=False)
    _reliable: dict = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.metrics = daily_metrics(self.facts)

    @property
    def day(self) -> date:
        """Анализируемый день: вчера относительно даты отчёта."""
        return self.report_date - timedelta(days=1)

    @property
    def first(self) -> date:
        return self.facts.index[0]

    def week(self, end: date | None = None) -> list[date]:
        end = end or self.day
        return [end - timedelta(days=i) for i in range(6, -1, -1)]

    def has(self, day: date) -> bool:
        return day in self.facts.index and not pd.isna(self.facts.at[day, "payments_total"])

    def value(self, column: str, day: date) -> float:
        frame = self.metrics if column in self.metrics.columns else self.facts
        if day not in frame.index:
            return float("nan")
        return float(frame.at[day, column])

    def same_weekday(self, column: str, day: date, weeks: int, only_reliable: bool = False,
                     positive: bool = False) -> list[float]:
        """Значения того же дня недели за `weeks` предыдущих недель."""
        values = []
        for i in range(1, weeks + 1):
            d = day - timedelta(days=7 * i)
            if not self.has(d):
                continue
            if only_reliable and not self.reliable(d):
                continue
            v = self.value(column, d)
            if np.isnan(v) or (positive and v <= 0):
                continue
            values.append(v)
        return values

    def channel_day(self, day: date) -> pd.DataFrame:
        return self.channels[self.channels["day"] == day].set_index("channel")

    def reliable(self, day: date) -> bool:
        """День пригоден для бизнес-правил: проверки качества за него не упали."""
        if day not in self._reliable:
            from prime.checks import day_is_reliable

            self._reliable[day] = self.has(day) and day_is_reliable(self, day)
        return self._reliable[day]

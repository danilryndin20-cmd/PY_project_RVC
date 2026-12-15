"""Окно истории, на котором считается отчёт: факты по дням, каналы, тарифы.

Отчет за дату D описывает день X = D − 1 и неделю X−6…X. В окно попадают только
дни не позже X — всё, что случилось после, отчёту за D неизвестно.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

from prime.config import Settings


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
    m["churn"] = facts["subs_ended"] / facts["active_end"].shift(1).replace(0, np.nan)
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

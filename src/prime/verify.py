"""Независимая сверка расчётов с источником: prime verify --date 2026-03-02 2026-08-23.

Отчёт считает дневные агрегаты в базе (source.py) и хранит их в SQLite. Здесь те же
числа получаются другим путём, чтобы ошибка одного пути не повторилась во втором:

* платежи: сырые строки за день ± сутки забираются целиком, а день UTC отбирается
  в pandas — так заодно проверяются границы дня и часовой пояс;
* активные подписки на конец дня: прямой подсчёт «оформлена раньше конца дня и не
  отменена до него», а не база + накопленная сумма оформлений и отмен, как в отчёте;
* выручка за неделю: одна сумма по сырым платежам за 7 дней;
* двойной счёт: у клиента нет дублей client_id (иначе соединение подписок с клиентами
  размножило бы строки), и сумма по каналам равна итогу.

Запросов немного и они за один день, поэтому базу команда не нагружает.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd
from sqlalchemy import Engine, text

from prime.config import Settings
from prime.source import read_facts
from prime.window import new_cancellations
from prime.source import bounds

log = logging.getLogger(__name__)

Q_RAW_PAYMENTS = """
select paid_at, status, amount
from {s}.payments
where paid_at >= :start - interval '1 day' and paid_at < :end + interval '1 day'
"""

Q_SUBSCRIPTIONS = """
select count(*) filter (where started_at < :end and (ended_at is null or ended_at >= :end)) as active_end,
       count(*) filter (where started_at >= :start and started_at < :end)                 as subs_started,
       count(*) filter (where ended_at >= :start and ended_at < :end)                     as subs_ended
from {s}.subscriptions
"""

Q_WEEK_REVENUE = """
select coalesce(sum(amount), 0) as revenue
from {s}.payments
where status = 'success' and paid_at >= :start and paid_at < :end
"""

Q_CLIENT_DUPLICATES = "select count(*) - count(distinct client_id) as duplicates from {s}.clients"

# Отток недели по С5 прямо по подпискам: база на начало недели и её отмены до конца недели.
# В отчёте то же получается из дневных итогов и срока жизни отмен — другой путь.
Q_COHORT = """
select count(*) filter (where started_at < :start and (ended_at is null or ended_at >= :start)) as base,
       count(*) filter (where started_at < :start and ended_at >= :start and ended_at < :end)   as cohort_ended
from {s}.subscriptions
"""


@dataclass
class Line:
    what: str
    ours: float
    source: float
    tolerance: float = 0.0

    @property
    def ok(self) -> bool:
        return abs(self.ours - self.source) <= self.tolerance


def _ours(conn: sqlite3.Connection, day: date) -> dict | None:
    row = conn.execute("select * from daily_facts where day = ?", (day.isoformat(),)).fetchone()
    if row is None:
        return None
    week = [(day - timedelta(days=i)).isoformat() for i in range(7)]
    week_kop = conn.execute(f"select sum(revenue_kop), count(*) from daily_facts where day in ({','.join('?' * 7)})",
                            week).fetchone()
    channels = conn.execute("select sum(revenue_kop), sum(active_end) from daily_channel where day = ?",
                            (day.isoformat(),)).fetchone()
    return {**dict(row), "week_kop": week_kop[0], "week_days": week_kop[1],
            "channel_kop": channels[0], "channel_active": channels[1]}


def verify_day(engine: Engine, conn: sqlite3.Connection, settings: Settings, report_date: date) -> list[Line]:
    """Сверка дня X = дата отчёта − 1."""
    day = report_date - timedelta(days=1)
    ours = _ours(conn, day)
    if ours is None:
        raise RuntimeError(f"День {day} ещё не загружен: сначала prime report --date {report_date}")
    s = settings.schema
    start, end = bounds(day, day)
    week_start, _ = bounds(max(settings.first_day, day - timedelta(days=6)), day)
    with engine.connect() as db:
        raw = pd.read_sql(text(Q_RAW_PAYMENTS.format(s=s)), db, params={"start": start, "end": end})
        subs = db.execute(text(Q_SUBSCRIPTIONS.format(s=s)), {"start": start, "end": end}).mappings().one()
        week = db.execute(text(Q_WEEK_REVENUE.format(s=s)), {"start": week_start, "end": end}).scalar_one()
        dup_clients = db.execute(text(Q_CLIENT_DUPLICATES.format(s=s))).scalar_one()
        cohort = db.execute(text(Q_COHORT.format(s=s)), {"start": week_start, "end": end}).mappings().one()

    # День UTC отбираем в Python, а не в SQL.
    paid = pd.to_datetime(raw["paid_at"], utc=True)
    raw = raw[paid.dt.date == day]
    ok = raw[raw["status"] == "success"]
    lines = [
        Line("Платежей всего", ours["payments_total"], len(raw)),
        Line("Успешных платежей", ours["payments_ok"], len(ok)),
        Line("Неуспешных платежей", ours["payments_failed"], int((raw["status"] == "failed").sum())),
        Line("Выручка за день, ₽", ours["revenue_kop"] / 100, float(ok["amount"].sum()), 0.01),
        Line("Новых подписок", ours["subs_started"], subs["subs_started"]),
        Line("Отмен подписок", ours["subs_ended"], subs["subs_ended"]),
        Line("Активных на конец дня", ours["active_end"], subs["active_end"]),
        Line("Выручка за 7 дней, ₽", (ours["week_kop"] or 0) / 100, float(week), 0.01),
        Line("Сумма по каналам = итог, ₽", (ours["channel_kop"] or 0) / 100, ours["revenue_kop"] / 100, 0.01),
        Line("Активные по каналам = итог", ours["channel_active"] or 0, ours["active_end"]),
        Line("Дублей client_id в clients", 0, dup_clients),
    ]
    # Отток по С5 — только для полной недели с загруженной базой и сроком жизни отмен.
    week = [day - timedelta(days=i) for i in range(6, -1, -1)]
    facts = read_facts(conn, week[0] - timedelta(days=1), day)
    new = new_cancellations(facts, week) if week[0] > settings.first_day else float("nan")
    base = facts.at[week[0] - timedelta(days=1), "active_end"]
    if new == new and base == base:
        lines += [Line("База на начало недели (С5)", base, cohort["base"]),
                  Line("Отмены из базы за неделю (С5)", facts.loc[week, "subs_ended"].sum() - new,
                       cohort["cohort_ended"])]
    else:
        log.info("verify: отток по С5 не сверяется — нет базы или срока жизни отмен в кэше")
    expected_days = min(7, (day - settings.first_day).days + 1)
    if ours["week_days"] != expected_days:
        lines.append(Line("Дней недели в хранилище", ours["week_days"], expected_days))
    return lines


def render(report_date: date, lines: list[Line]) -> str:
    def fmt(v: float) -> str:
        return f"{v:,.2f}".replace(",", " ").replace(".", ",") if v != int(v) else f"{int(v):,}".replace(",", " ")

    width = max(len(x.what) for x in lines)
    out = [f"Сверка отчёта на {report_date:%d.%m.%Y} (день {report_date - timedelta(days=1):%d.%m}):",
           f"  {'':<{width}}  {'отчёт':>15}  {'источник':>15}"]
    for x in lines:
        out.append(f"  {x.what:<{width}}  {fmt(x.ours):>15}  {fmt(x.source):>15}  {'✅' if x.ok else '❌'}")
    bad = sum(not x.ok for x in lines)
    out.append("  Итог: всё сходится" if not bad else f"  Итог: расхождений {bad}")
    return "\n".join(out)

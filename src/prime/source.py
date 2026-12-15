"""Загрузка из учебной базы ПРАЙМ: дневные агрегаты, посчитанные в самой базе.

Принципы:

* считаем в базе, в Python приходят сотни строк, а не миллионы;
* значения — только параметрами SQL (:start, :end), никаких f-строк со значениями;
  в текст подставляется лишь имя схемы из конфигурации, проверенное регуляркой;
* дни — по UTC, границы полуоткрытые: start <= t < end;
* день без событий в базе — явный ноль: календарь строится в Python, а не из group by,
  поэтому пропавший день не исчезает, а виден как ноль;
* в локальное хранилище кладём только дни, которых там ещё нет; повторная загрузка
  того же диапазона заменяет строки (delete + insert в одной транзакции).

Активные подписки на конец дня d: started_at < конец d и (ended_at is null или ended_at >= конец d).
Отмена, случившаяся позже d, в отчёте за d ещё не видна — это и есть «без информации из будущего».
Считаем через накопленную сумму: база на начало диапазона + оформления − отмены по дням.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, time, timedelta, timezone

import pandas as pd
from sqlalchemy import Engine, text

from prime import store
from prime.config import Settings

log = logging.getLogger(__name__)

NO_CHANNEL = "без канала"
CHUNK_DAYS = 92  # один запрос — не больше квартала, чтобы уложиться в тайм-аут сервера

FACT_COLUMNS = [
    "payments_total", "payments_ok", "payments_failed", "payments_refunded", "revenue_kop",
    "bad_amount", "bad_status", "orphan_payments", "dup_charges",
    "subs_started", "subs_ended", "active_end",
    "tx_count", "tx_ok_kop", "usage_count", "usage_bad", "tickets",
]
CHANNEL_COLUMNS = ["payments_ok", "revenue_kop", "subs_started", "subs_ended", "active_end"]

Q_PAYMENTS = """
select (p.paid_at at time zone 'UTC')::date                                           as day,
       count(*)                                                                       as payments_total,
       count(*) filter (where p.status = 'success')                                   as payments_ok,
       count(*) filter (where p.status = 'failed')                                    as payments_failed,
       count(*) filter (where p.status = 'refunded')                                  as payments_refunded,
       (coalesce(sum(p.amount) filter (where p.status = 'success'), 0) * 100)::bigint as revenue_kop,
       count(*) filter (where p.amount is null or p.amount <= 0)                      as bad_amount,
       count(*) filter (where p.status is null
                          or p.status not in ('success', 'failed', 'refunded'))       as bad_status
from {s}.payments p
where p.paid_at >= :start and p.paid_at < :end
group by 1
"""

# Платёж, который ссылается на несуществующую подписку: внешних ключей в базе нет.
Q_ORPHANS = """
select (p.paid_at at time zone 'UTC')::date as day, count(*) as orphan_payments
from {s}.payments p
left join {s}.subscriptions s on s.subscription_id = p.subscription_id
where p.paid_at >= :start and p.paid_at < :end and s.subscription_id is null
group by 1
"""

# Повторное списание: успешный платёж той же подписки на ту же сумму меньше чем через час
# после предыдущего. Окно начинаем на час раньше, чтобы поймать пары через полночь.
Q_DUPLICATES = """
with ordered as (
    select paid_at, amount,
           lag(paid_at) over w as prev_at,
           lag(amount)  over w as prev_amount
    from {s}.payments
    where status = 'success' and paid_at >= :early and paid_at < :end
    window w as (partition by subscription_id order by paid_at)
)
select (paid_at at time zone 'UTC')::date as day, count(*) as dup_charges
from ordered
where paid_at >= :start and amount = prev_amount and paid_at - prev_at < interval '1 hour'
group by 1
"""

# Выручка и платежи по каналу привлечения владельца подписки.
# Соединение платёж → подписка → владелец: у каждого платежа ровно одна подписка
# и ровно один владелец, поэтому строки не размножаются (subscription_members не трогаем).
Q_PAY_CHANNEL = """
select (p.paid_at at time zone 'UTC')::date                                           as day,
       coalesce(c.acquisition_channel, :no_channel)                     as channel,
       count(*) filter (where p.status = 'success')                                   as payments_ok,
       (coalesce(sum(p.amount) filter (where p.status = 'success'), 0) * 100)::bigint as revenue_kop
from {s}.payments p
join {s}.subscriptions s on s.subscription_id = p.subscription_id
left join {s}.clients c on c.client_id = s.owner_client_id
where p.paid_at >= :start and p.paid_at < :end
group by 1, 2
"""

Q_STARTS = """
select (s.started_at at time zone 'UTC')::date                     as day,
       coalesce(c.acquisition_channel, :no_channel)  as channel,
       count(*)                                                    as subs_started
from {s}.subscriptions s
left join {s}.clients c on c.client_id = s.owner_client_id
where s.started_at >= :start and s.started_at < :end
group by 1, 2
"""

Q_ENDS = """
select (s.ended_at at time zone 'UTC')::date                       as day,
       coalesce(c.acquisition_channel, :no_channel)  as channel,
       count(*)                                                    as subs_ended
from {s}.subscriptions s
left join {s}.clients c on c.client_id = s.owner_client_id
where s.ended_at >= :start and s.ended_at < :end
group by 1, 2
"""

# Активные на момент :start (начало диапазона) по каналам.
Q_ACTIVE_BASE = """
select coalesce(c.acquisition_channel, :no_channel)  as channel,
       count(*)                                                    as active
from {s}.subscriptions s
left join {s}.clients c on c.client_id = s.owner_client_id
where s.started_at < :start and (s.ended_at is null or s.ended_at >= :start)
group by 1
"""

Q_TRANSACTIONS = """
select (occurred_at at time zone 'UTC')::date                                       as day,
       count(*)                                                                     as tx_count,
       (coalesce(sum(amount) filter (where status = 'success'), 0) * 100)::bigint   as tx_ok_kop
from {s}.transactions
where occurred_at >= :start and occurred_at < :end
group by 1
"""

Q_USAGE = """
select (started_at at time zone 'UTC')::date               as day,
       count(*)                                            as usage_count,
       count(*) filter (where ended_at < started_at)       as usage_bad
from {s}.service_usage
where started_at >= :start and started_at < :end
group by 1
"""

Q_TICKETS = """
select (created_at at time zone 'UTC')::date as day, count(*) as tickets
from {s}.support_tickets
where created_at >= :start and created_at < :end
group by 1
"""

Q_TARIFFS = """
select tariff_id, tariff_name, monthly_fee::float as monthly_fee, valid_from, valid_to
from {s}.tariffs
order by tariff_id, valid_from
"""


def bounds(first: date, last: date) -> tuple[datetime, datetime]:
    """Полночь первого дня и полночь дня после последнего, UTC."""
    start = datetime.combine(first, time.min, tzinfo=timezone.utc)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return start, end


def calendar(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def _frame(connection, sql: str, schema: str, params: dict) -> pd.DataFrame:
    result = connection.execute(text(sql.format(s=schema)), params)
    frame = pd.DataFrame(result.mappings().all())
    if frame.empty:
        frame = pd.DataFrame(columns=list(result.keys()))
    if "day" in frame:
        frame["day"] = [d if isinstance(d, date) else pd.Timestamp(d).date() for d in frame["day"]]
    return frame


def _by_day(frame: pd.DataFrame, days: list[date], columns: list[str]) -> pd.DataFrame:
    out = frame.set_index("day")[columns].reindex(days).fillna(0)
    return out.astype("int64")


def load_range(engine: Engine, settings: Settings, first: date, last: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Дневные факты и разрез по каналам за [first, last] прямо из базы."""
    start, end = bounds(first, last)
    params = {"start": start, "end": end, "no_channel": NO_CHANNEL}
    days = calendar(first, last)
    s = settings.schema

    with engine.connect() as connection:
        pay = _frame(connection, Q_PAYMENTS, s, params)
        orphans = _frame(connection, Q_ORPHANS, s, params)
        dups = _frame(connection, Q_DUPLICATES, s, {"start": start, "end": end, "early": start - timedelta(hours=1)})
        pay_ch = _frame(connection, Q_PAY_CHANNEL, s, params)
        starts = _frame(connection, Q_STARTS, s, params)
        ends = _frame(connection, Q_ENDS, s, params)
        base = _frame(connection, Q_ACTIVE_BASE, s, {"start": start, "no_channel": NO_CHANNEL})
        tx = _frame(connection, Q_TRANSACTIONS, s, params)
        usage = _frame(connection, Q_USAGE, s, params)
        tickets = _frame(connection, Q_TICKETS, s, params)

    # --- разрез по каналам: полная сетка день × канал ---
    channels = sorted(
        set(pay_ch.get("channel", [])) | set(starts.get("channel", []))
        | set(ends.get("channel", [])) | set(base.get("channel", []))
    )
    grid = pd.MultiIndex.from_product([days, channels], names=["day", "channel"])
    ch = pd.DataFrame(index=grid)
    for frame, cols in ((pay_ch, ["payments_ok", "revenue_kop"]), (starts, ["subs_started"]), (ends, ["subs_ended"])):
        # Пустой результат (день без событий) всё равно имеет колонки day и channel — join не ломается.
        part = frame.set_index(["day", "channel"])[cols]
        ch = ch.join(part, how="left")
    ch = ch.fillna(0).astype("int64")
    base_by_channel = base.set_index("channel")["active"] if not base.empty else pd.Series(dtype="int64")
    flow = (ch["subs_started"] - ch["subs_ended"]).groupby(level="channel").cumsum()
    start_level = pd.Series(ch.index.get_level_values("channel"), index=ch.index).map(base_by_channel).fillna(0)
    ch["active_end"] = (start_level + flow).astype("int64")
    ch = ch.reset_index()

    # --- дневные факты ---
    daily = pd.concat(
        [
            _by_day(pay, days, ["payments_total", "payments_ok", "payments_failed", "payments_refunded",
                                "revenue_kop", "bad_amount", "bad_status"]),
            _by_day(orphans, days, ["orphan_payments"]),
            _by_day(dups, days, ["dup_charges"]),
            _by_day(tx, days, ["tx_count", "tx_ok_kop"]),
            _by_day(usage, days, ["usage_count", "usage_bad"]),
            _by_day(tickets, days, ["tickets"]),
        ],
        axis=1,
    )
    per_day = ch.groupby("day")[["subs_started", "subs_ended", "active_end"]].sum()
    daily = daily.join(per_day.reindex(days).fillna(0).astype("int64"))
    daily.index.name = "day"
    return daily[FACT_COLUMNS].reset_index(), ch


def load_tariffs(engine: Engine, settings: Settings) -> pd.DataFrame:
    with engine.connect() as connection:
        return _frame(connection, Q_TARIFFS, settings.schema, {})


def _write_range(conn: sqlite3.Connection, daily: pd.DataFrame, channels: pd.DataFrame, first: date, last: date) -> None:
    loaded_at = store.now()
    with store.transaction(conn):
        conn.execute("delete from daily_facts where day between ? and ?", (first.isoformat(), last.isoformat()))
        conn.execute("delete from daily_channel where day between ? and ?", (first.isoformat(), last.isoformat()))
        conn.executemany(
            f"insert into daily_facts (day, {', '.join(FACT_COLUMNS)}, loaded_at) "
            f"values (?, {', '.join('?' for _ in FACT_COLUMNS)}, ?)",
            [
                (row["day"].isoformat(), *(int(row[c]) for c in FACT_COLUMNS), loaded_at)
                for row in daily.to_dict("records")
            ],
        )
        conn.executemany(
            f"insert into daily_channel (day, channel, {', '.join(CHANNEL_COLUMNS)}) "
            f"values (?, ?, {', '.join('?' for _ in CHANNEL_COLUMNS)})",
            [
                (row["day"].isoformat(), row["channel"], *(int(row[c]) for c in CHANNEL_COLUMNS))
                for row in channels.to_dict("records")
            ],
        )


def _write_tariffs(conn: sqlite3.Connection, tariffs: pd.DataFrame) -> None:
    with store.transaction(conn):
        conn.execute("delete from tariffs")
        conn.executemany(
            "insert into tariffs (tariff_id, tariff_name, monthly_fee, valid_from, valid_to) values (?, ?, ?, ?, ?)",
            [
                (int(r["tariff_id"]), r["tariff_name"], float(r["monthly_fee"]),
                 pd.Timestamp(r["valid_from"]).date().isoformat(), pd.Timestamp(r["valid_to"]).date().isoformat())
                for r in tariffs.to_dict("records")
            ],
        )


def _missing_ranges(conn: sqlite3.Connection, first: date, last: date) -> list[tuple[date, date]]:
    """Непрерывные куски дней из [first, last], которых ещё нет в daily_facts."""
    have = {
        r["day"]
        for r in conn.execute(
            "select day from daily_facts where day between ? and ?", (first.isoformat(), last.isoformat())
        )
    }
    ranges: list[tuple[date, date]] = []
    for day in calendar(first, last):
        if day.isoformat() in have:
            continue
        if ranges and ranges[-1][1] == day - timedelta(days=1) and (day - ranges[-1][0]).days < CHUNK_DAYS:
            ranges[-1] = (ranges[-1][0], day)
        else:
            ranges.append((day, day))
    return ranges


class Loader:
    """Подключение к базе открывается, только если чего-то не хватает в локальном хранилище."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self.conn, self.settings = conn, settings
        self._engine: Engine | None = None

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            from prime.config import get_engine

            self._engine = get_engine(self.settings)
        return self._engine

    def ensure_facts(self, first: date, last: date) -> int:
        """Догрузить недостающие дни. Вернуть число загруженных дней."""
        first = max(first, self.settings.first_day)
        if last < first:
            return 0
        loaded = 0
        for a, b in _missing_ranges(self.conn, first, last):
            daily, channels = load_range(self.engine, self.settings, a, b)
            _write_range(self.conn, daily, channels, a, b)
            loaded += len(daily)
            log.info(
                "Загружено из базы за %s…%s: дней %d, платежей %d, транзакций %d, сессий %d",
                a, b, len(daily), daily["payments_total"].sum(), daily["tx_count"].sum(), daily["usage_count"].sum(),
            )
        if not loaded:
            log.info("Факты за %s…%s уже в локальном хранилище, в базу не ходим", first, last)
        return loaded

    def ensure_tariffs(self) -> None:
        have = self.conn.execute("select count(*) from tariffs").fetchone()[0]
        if not have:
            tariffs = load_tariffs(self.engine, self.settings)
            _write_tariffs(self.conn, tariffs)
            log.info("Справочник тарифов загружен: %d строк", len(tariffs))

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()


def read_facts(conn: sqlite3.Connection, first: date, last: date) -> pd.DataFrame:
    """Факты по дням из локального хранилища; индекс — полный календарь, незагруженные дни — NaN."""
    rows = conn.execute(
        "select * from daily_facts where day between ? and ? order by day", (first.isoformat(), last.isoformat())
    ).fetchall()
    frame = pd.DataFrame([dict(r) for r in rows], columns=["day", *FACT_COLUMNS, "loaded_at"])
    frame["day"] = [date.fromisoformat(d) for d in frame["day"]]
    frame = frame.set_index("day").drop(columns="loaded_at").reindex(calendar(first, last))
    frame.index.name = "day"
    return frame.astype("float64")


def read_channels(conn: sqlite3.Connection, first: date, last: date) -> pd.DataFrame:
    rows = conn.execute(
        "select * from daily_channel where day between ? and ? order by day, channel",
        (first.isoformat(), last.isoformat()),
    ).fetchall()
    frame = pd.DataFrame([dict(r) for r in rows], columns=["day", "channel", *CHANNEL_COLUMNS])
    frame["day"] = [date.fromisoformat(d) for d in frame["day"]]
    return frame


def read_tariffs(conn: sqlite3.Connection) -> pd.DataFrame:
    rows = conn.execute("select * from tariffs order by tariff_id, valid_from").fetchall()
    frame = pd.DataFrame([dict(r) for r in rows], columns=["tariff_id", "tariff_name", "monthly_fee", "valid_from", "valid_to"])
    for column in ("valid_from", "valid_to"):
        frame[column] = [date.fromisoformat(d) for d in frame[column]]
    return frame

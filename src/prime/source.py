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
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone

import pandas as pd
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from prime import store
from prime.config import Settings
from prime.window import AGE_COLUMNS

log = logging.getLogger(__name__)

NO_CHANNEL = "без канала"
CHUNK_DAYS = 92  # один запрос — не больше квартала, чтобы уложиться в тайм-аут сервера

FACT_COLUMNS = [
    "payments_total", "payments_ok", "payments_failed", "payments_refunded", "revenue_kop",
    "bad_amount", "bad_status", "orphan_payments", "dup_charges",
    "subs_started", "subs_ended", "active_end",
    "tx_count", "tx_ok_kop", "unknown_mcc", "usage_count", "usage_bad", "tickets",
]
# null_mcc хранится отдельно от FACT_COLUMNS: в кэше прошлых версий его нет (NULL — не разделено).
# Срок жизни отменённых подписок в календарных днях UTC: ends_age0 — отменена в день оформления,
# …, ends_age6 — на шестой день; ends_invalid — отмена раньше оформления. Нужны для оттока по С5:
# из отмен недели вычитаются подписки, оформленные в той же неделе. В кэше прошлых версий — NULL.
STORED_COLUMNS = [*FACT_COLUMNS, "null_mcc", *AGE_COLUMNS]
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

# Повторное списание (как на С3 и в Проекте 1): платежи одной подписки на одну сумму,
# упорядоченные по времени, и разрыв с предыдущим меньше окна (20 минут, [checks] в config.toml).
# В отличие от Проекта 1 берём только успешные платежи: отказ и успешный повтор через
# минуту — обычная повторная попытка оплаты, а не двойное списание.
# Окно чтения начинаем раньше на ту же величину, чтобы поймать пары через полночь.
Q_DUPLICATES = """
with ordered as (
    select paid_at,
           paid_at - lag(paid_at) over w as gap
    from {s}.payments
    where status = 'success' and paid_at >= :early and paid_at < :end
    window w as (partition by subscription_id, amount order by paid_at, payment_id)
)
select (paid_at at time zone 'UTC')::date as day, count(*) as dup_charges
from ordered
where paid_at >= :start and gap < :gap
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

# Итоги по подпискам — отдельно от разреза, без соединения с clients. Если соединение
# размножит или потеряет строки, сумма каналов разойдётся с этими итогами (проверка reconcile).
Q_STARTS_TOTAL = """
select (started_at at time zone 'UTC')::date as day, count(*) as subs_started
from {s}.subscriptions
where started_at >= :start and started_at < :end
group by 1
"""

# Итог отмен и их срок жизни: разница календарных дат UTC отмены и оформления (не часы).
Q_ENDS_TOTAL = """
select day, count(*) as subs_ended,
       count(*) filter (where age < 0) as ends_invalid,
       count(*) filter (where age = 0) as ends_age0,
       count(*) filter (where age = 1) as ends_age1,
       count(*) filter (where age = 2) as ends_age2,
       count(*) filter (where age = 3) as ends_age3,
       count(*) filter (where age = 4) as ends_age4,
       count(*) filter (where age = 5) as ends_age5,
       count(*) filter (where age = 6) as ends_age6
from (
    select (ended_at at time zone 'UTC')::date as day,
           (ended_at at time zone 'UTC')::date - (started_at at time zone 'UTC')::date as age
    from {s}.subscriptions
    where ended_at >= :start and ended_at < :end
) e
group by 1
"""

Q_ACTIVE_TOTAL = """
select count(*) as active
from {s}.subscriptions
where started_at < :start and (ended_at is null or ended_at >= :start)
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

# Перечень кодов проекта (13 из 17 значений в данных): коды, которые есть и в списке ISO 18245,
# и в списках Visa и Mastercard (README, «Как проверяем MCC»). 1234, 4242, 8888 и 9999 нет ни в
# одном из них — это недопустимые значения, но что стояло на их месте, перечень не говорит.
# Присутствие в перечне не доказывает правильность: замену одного допустимого кода другим
# видно только по второму источнику — сервису операции. На учебной базе такой замены в сервисах
# нет, а четыре недопустимых кода стоят в каждом сервисе с его чеком (README). Пустой — отдельно.
KNOWN_MCC = (4111, 4814, 5411, 5541, 5691, 5735, 5812, 5912, 5999, 6011, 7512, 7841, 7995)

Q_TRANSACTIONS = """
select (occurred_at at time zone 'UTC')::date                                       as day,
       count(*)                                                                     as tx_count,
       count(*) filter (where mcc_code is not null and not (mcc_code = any(:known_mcc))) as unknown_mcc,
       count(*) filter (where mcc_code is null)                                     as null_mcc,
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
        gap = timedelta(minutes=settings.checks.get("duplicates_window_minutes", 20))
        dups = _frame(connection, Q_DUPLICATES, s, {"start": start, "end": end, "early": start - gap, "gap": gap})
        pay_ch = _frame(connection, Q_PAY_CHANNEL, s, params)
        starts = _frame(connection, Q_STARTS, s, params)
        ends = _frame(connection, Q_ENDS, s, params)
        base = _frame(connection, Q_ACTIVE_BASE, s, {"start": start, "no_channel": NO_CHANNEL})
        tx = _frame(connection, Q_TRANSACTIONS, s, {**params, "known_mcc": list(KNOWN_MCC)})
        usage = _frame(connection, Q_USAGE, s, params)
        tickets = _frame(connection, Q_TICKETS, s, params)
        starts_total = _frame(connection, Q_STARTS_TOTAL, s, params)
        ends_total = _frame(connection, Q_ENDS_TOTAL, s, params)
        base_total = _frame(connection, Q_ACTIVE_TOTAL, s, {"start": start})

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
            _by_day(tx, days, ["tx_count", "tx_ok_kop", "unknown_mcc", "null_mcc"]),
            _by_day(usage, days, ["usage_count", "usage_bad"]),
            _by_day(tickets, days, ["tickets"]),
            _by_day(starts_total, days, ["subs_started"]),
            _by_day(ends_total, days, ["subs_ended", *AGE_COLUMNS]),
        ],
        axis=1,
    )
    # Активные на конец дня: база на начало диапазона + накопленные оформления − отмены.
    base = int(base_total["active"].iloc[0]) if not base_total.empty else 0
    daily["active_end"] = (base + (daily["subs_started"] - daily["subs_ended"]).cumsum()).astype("int64")
    daily.index.name = "day"
    return daily[STORED_COLUMNS].reset_index(), ch


def load_tariffs(engine: Engine, settings: Settings) -> pd.DataFrame:
    with engine.connect() as connection:
        return _frame(connection, Q_TARIFFS, settings.schema, {})


def _int(value) -> int | None:
    return None if value is None or pd.isna(value) else int(value)


def _write_range(conn: sqlite3.Connection, daily: pd.DataFrame, channels: pd.DataFrame, first: date, last: date) -> None:
    loaded_at = store.now()
    with nullcontext() if conn.in_transaction else store.transaction(conn):
        conn.execute("delete from daily_facts where day between ? and ?", (first.isoformat(), last.isoformat()))
        conn.execute("delete from daily_channel where day between ? and ?", (first.isoformat(), last.isoformat()))
        conn.executemany(
            f"insert into daily_facts (day, {', '.join(STORED_COLUMNS)}, loaded_at) "
            f"values (?, {', '.join('?' for _ in STORED_COLUMNS)}, ?)",
            [
                (row["day"].isoformat(), *(_int(row.get(c)) for c in STORED_COLUMNS), loaded_at)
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
    with nullcontext() if conn.in_transaction else store.transaction(conn):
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
        self._ages_unavailable = False   # база недоступна — не повторять попытку на каждой дате backfill

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            from prime.config import get_engine

            self._engine = get_engine(self.settings)
        return self._engine

    def refresh_window(self, first: date, last: date) -> tuple[list[date], bool]:
        """Перечитать окно при исправлении исходных данных. При сбое старый кэш остаётся.

        Вернуть дни, у которых изменились факты или разрез, и признак изменения справочника тарифов:
        по ним вызывающий помечает зависимые сохранённые отчёты как устаревшие.
        """
        daily, channels = load_range(self.engine, self.settings, first, last)
        tariffs = load_tariffs(self.engine, self.settings)
        if tariffs.empty:
            raise ValueError("Пустой справочник тарифов. Кэш сохранён без изменений.")
        before = self._snapshot(first, last)
        old_tariffs = self.conn.execute("select * from tariffs order by tariff_id, valid_from").fetchall()
        with store.transaction(self.conn):
            _write_range(self.conn, daily, channels, first, last)
            _write_tariffs(self.conn, tariffs)
        after = self._snapshot(first, last)
        changed = sorted(d for d in set(before) | set(after) if before.get(d) != after.get(d))
        new_tariffs = self.conn.execute("select * from tariffs order by tariff_id, valid_from").fetchall()
        tariffs_changed = [tuple(r) for r in old_tariffs] != [tuple(r) for r in new_tariffs]
        log.info("Заново загружены факты, каналы и тарифы за %s…%s; изменились дни: %d, тарифы: %s",
                 first, last, len(changed), "да" if tariffs_changed else "нет")
        return changed, tariffs_changed

    def _snapshot(self, first: date, last: date) -> dict[date, tuple]:
        """Содержимое кэша по дням (без отметки времени загрузки) — чтобы найти изменённые дни."""
        bounds_ = (first.isoformat(), last.isoformat())
        out: dict[date, list] = {}
        for row in self.conn.execute(f"select day, {', '.join(STORED_COLUMNS)} from daily_facts "
                                     "where day between ? and ?", bounds_):
            out.setdefault(date.fromisoformat(row[0]), []).append(tuple(row[1:]))
        for row in self.conn.execute(f"select day, channel, {', '.join(CHANNEL_COLUMNS)} from daily_channel "
                                     "where day between ? and ? order by channel", bounds_):
            out.setdefault(date.fromisoformat(row[0]), []).append(tuple(row[1:]))
        return {d: tuple(v) for d, v in out.items()}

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
        self._refresh_mcc(first, last)
        self._refresh_ages(first, last)
        if not loaded:
            log.info("Факты за %s…%s уже в локальном хранилище", first, last)
        return loaded

    def _refresh_mcc(self, first: date, last: date) -> None:
        """Обновить только счётчик старого кэша. При сбое оставить NULL и доступ к отчёту."""
        rows = self.conn.execute(
            "select day, tx_count from daily_facts where day between ? and ? "
            "and unknown_mcc is null order by day", (first.isoformat(), last.isoformat())
        ).fetchall()
        if not rows:
            return
        missing = {date.fromisoformat(r["day"]): r["tx_count"] for r in rows}
        start_day = min(missing)
        try:
            with self.engine.connect() as connection:
                while start_day <= max(missing):
                    end_day = min(max(missing), start_day + timedelta(days=CHUNK_DAYS - 1))
                    start, end = bounds(start_day, end_day)
                    tx = _frame(connection, Q_TRANSACTIONS, self.settings.schema,
                                {"start": start, "end": end, "known_mcc": list(KNOWN_MCC)})
                    # Не смешиваем снимки, если число операций изменилось.
                    counts = {r.day: (r.tx_count, r.unknown_mcc, getattr(r, "null_mcc", None))
                              for r in tx.itertuples()}
                    updates = []
                    for day in calendar(start_day, end_day):
                        if day not in missing:
                            continue
                        volume, unknown, empty = counts.get(day, (0, 0, 0))
                        if volume == missing[day]:
                            updates.append((int(unknown), _int(empty), day.isoformat()))
                        else:
                            log.warning("MCC за %s пропущены: изменилось число транзакций", day)
                    with store.transaction(self.conn):
                        self.conn.executemany("update daily_facts set unknown_mcc=?, null_mcc=? where day=?",
                                              updates)
                    start_day = end_day + timedelta(days=1)
        except (RuntimeError, SQLAlchemyError) as error:
            log.warning("Не удалось обновить MCC в кэше (%s)", type(error).__name__)

    def _refresh_ages(self, first: date, last: date) -> None:
        """Дополнить старый кэш сроком жизни отмен (для оттока по С5). При сбое оставить NULL.

        Как и для MCC: обновляем день, только если число отмен в базе совпало с кэшем;
        иначе кэш и база разошлись, и смешивать их нельзя — нужен report --refresh.
        """
        rows = self.conn.execute(
            "select day, subs_ended from daily_facts where day between ? and ? "
            "and ends_age0 is null order by day", (first.isoformat(), last.isoformat())
        ).fetchall()
        if not rows or self._ages_unavailable:
            return
        missing = {date.fromisoformat(r["day"]): r["subs_ended"] for r in rows}
        start_day = min(missing)
        try:
            with self.engine.connect() as connection:
                while start_day <= max(missing):
                    end_day = min(max(missing), start_day + timedelta(days=CHUNK_DAYS - 1))
                    start, end = bounds(start_day, end_day)
                    ends = _frame(connection, Q_ENDS_TOTAL, self.settings.schema, {"start": start, "end": end})
                    by_day = {r["day"]: r for r in ends.to_dict("records")}
                    updates = []
                    for day in calendar(start_day, end_day):
                        if day not in missing:
                            continue
                        row = by_day.get(day, {"subs_ended": 0, **{c: 0 for c in AGE_COLUMNS}})
                        if int(row["subs_ended"]) == missing[day]:
                            updates.append((*(int(row[c]) for c in AGE_COLUMNS), day.isoformat()))
                        else:
                            log.warning("Срок жизни отмен за %s не записан: число отмен в базе изменилось", day)
                    with store.transaction(self.conn):
                        self.conn.executemany(
                            f"update daily_facts set {', '.join(c + '=?' for c in AGE_COLUMNS)} where day=?", updates)
                    start_day = end_day + timedelta(days=1)
        except (RuntimeError, SQLAlchemyError) as error:
            self._ages_unavailable = True
            log.warning("Не удалось дополнить срок жизни отмен в кэше (%s): отток по С5 не рассчитывается "
                        "для дней без него; нужен report --refresh при доступной базе", type(error).__name__)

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
    frame = pd.DataFrame([dict(r) for r in rows], columns=["day", *STORED_COLUMNS, "loaded_at"])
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

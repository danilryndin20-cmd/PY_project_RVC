"""Проверка SQL из prime.source на настоящей PostgreSQL с маленькой фикстурой по словарю данных.

Учебного сервера в проверке нет. Тест создаёт в ЛОКАЛЬНОЙ базе отдельную схему, кладёт в неё
десяток строк по словарю (часть III требований) и сравнивает результат load_range с ожиданием,
посчитанным вручную по этим строкам. В конце схема удаляется.

Запуск (нужна своя локальная PostgreSQL; учебную базу сюда не подставлять):

    PRIME_TEST_PG_DSN=postgresql+psycopg://postgres@localhost:5432/prime_test uv run pytest tests/test_postgres.py

Без PRIME_TEST_PG_DSN тест пропускается.

Крайние случаи фикстуры:
* платёж в 02:50 по Москве — это 23:50 UTC предыдущего дня; сессия базы — и в UTC, и в Europe/Moscow;
* отмена ровно в полночь UTC — подписка ещё активна на конец предыдущего дня;
* повторное списание (С3, Проект 1): та же подписка и сумма меньше чем через 20 минут, в том числе
  через полночь и с платежом другой суммы между ними; повторы через 30 и 65 минут не считаются;
* failed, refunded, неизвестный статус, нулевая сумма, платёж без подписки;
* подписка «на семью» (subscription_members) — выручка владельца не размножается;
* клиент без канала привлечения — «без канала»;
* неизвестный и пустой MCC — отдельно;
* пересекающиеся цены тарифа;
* пустой диапазон и события ровно в 00:00 следующего дня (в отчёт попадать не должны).
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from prime import checks, source, store
from prime.config import get_engine, load_settings

DSN = os.environ.get("PRIME_TEST_PG_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="нет PRIME_TEST_PG_DSN: локальная PostgreSQL не задана")

SCHEMA = "prime_audit_fixture"
FIRST, LAST = date(2026, 6, 1), date(2026, 6, 3)


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"prime-fixture/{name}"))


DDL = f"""
drop schema if exists {SCHEMA} cascade;
create schema {SCHEMA};
create table {SCHEMA}.clients (client_id uuid primary key, registered_at timestamptz, region_code integer,
    time_zone text, birth_year integer, acquisition_channel text, kyc_level integer);
create table {SCHEMA}.subscriptions (subscription_id uuid primary key, owner_client_id uuid, tariff_id integer,
    started_at timestamptz, ended_at timestamptz, is_trial boolean, partner_id integer, cancel_reason text);
create table {SCHEMA}.subscription_members (subscription_id uuid, client_id uuid, joined_at timestamptz,
    left_at timestamptz);
create table {SCHEMA}.tariffs (tariff_id integer, tariff_name text, monthly_fee numeric(12,2),
    cashback_rate numeric(6,4), share_slots integer, valid_from date, valid_to date);
create table {SCHEMA}.payments (payment_id uuid primary key, subscription_id uuid, paid_at timestamptz,
    amount numeric(12,2), status text, payment_method text);
create table {SCHEMA}.transactions (transaction_id uuid primary key, client_id uuid, occurred_at timestamptz,
    amount numeric(12,2), mcc_code integer, service_id integer, channel text, status text);
create table {SCHEMA}.service_usage (usage_id uuid primary key, client_id uuid, service_id integer,
    started_at timestamptz, ended_at timestamptz, device_type text);
create table {SCHEMA}.support_tickets (ticket_id uuid primary key, client_id uuid, created_at timestamptz,
    resolved_at timestamptz, category text, text text);
"""

CLIENTS = [  # client, channel
    ("c1", "organic"), ("c2", "partner_telecom"), ("c3", None), ("c4", "organic"),
]
SUBSCRIPTIONS = [  # id, owner, tariff, started_at, ended_at, reason
    ("s1", "c1", 1, "2026-05-01 10:00+00", None, None),
    ("s2", "c2", 2, "2026-05-10 10:00+00", "2026-06-02 00:00:00+00", "too_expensive"),  # ровно полночь
    ("s3", "c3", 1, "2026-06-01 23:59:59+00", None, None),                              # без канала
    ("s5", "c4", 1, "2026-04-01 10:00+00", "2026-06-03 12:00+00", "not_using"),
    ("s7", "c1", 1, "2026-05-01 10:00+00", "2026-05-20 10:00+00", "other"),              # закончилась до периода
]
MEMBERS = [("s1", "c2"), ("s1", "c4")]  # семья: двое подключены к подписке c1
TARIFFS = [  # пересечение цен тарифа 1 с 15.03 по 31.03.2026
    (1, "Базовый", 299, "2025-01-01", "2026-03-31"),
    (1, "Базовый", 349, "2026-03-15", "2099-12-31"),
    (2, "Расширенный", 499, "2025-01-01", "2099-12-31"),
]
PAYMENTS = [  # id, subscription, paid_at, amount, status
    ("p0", "s1", "2026-05-31 23:59:59+00", 299, "success"),   # до периода
    ("p1", "s1", "2026-06-01 10:00+00", 299, "success"),
    ("p12", "s1", "2026-06-01 10:10+00", 149, "success"),    # другая сумма между двумя одинаковыми
    ("p2", "s1", "2026-06-01 10:15+00", 299, "success"),      # повтор: 15 минут после p1 (окно С3 — 20 минут)
    ("p11", "s1", "2026-06-01 11:20+00", 299, "success"),     # не повтор: 65 минут после p2
    ("p3", "s2", "2026-06-01 12:00+00", 499, "failed"),
    ("p4", "s2", "2026-06-01 12:05+00", 499, "success"),      # не повтор: предыдущий — failed
    ("p5", "s2", "2026-06-02 09:00+00", 499, "refunded"),
    ("p6", "s3", "2026-06-02 02:50+03", 349, "success"),      # 01.06 23:50 UTC
    ("p7", "s3", "2026-06-02 00:05+00", 349, "success"),      # повтор через полночь, 15 минут
    ("p13", "s1", "2026-06-02 15:00+00", 299, "success"),
    ("p14", "s1", "2026-06-02 15:30+00", 299, "success"),     # не повтор: 30 минут, больше окна С3
    ("p8", "missing", "2026-06-03 08:00+00", 100, "success"), # подписки нет
    ("p9", "s1", "2026-06-03 09:00+00", 0, "success"),        # нулевая сумма
    ("p10", "s5", "2026-06-03 10:00+00", 299, "pending"),     # неизвестный статус
]
TRANSACTIONS = [  # id, client, occurred_at, amount, mcc, status
    ("t1", "c1", "2026-06-01 08:00+00", 1000, 5411, "success"),
    ("t2", "c1", "2026-06-01 09:00+00", 500, 9999, "success"),   # неизвестный код
    ("t3", "c2", "2026-06-01 10:00+00", 200, None, "declined"),  # пустой код
    ("t4", "c3", "2026-06-02 10:00+00", 300, 5812, "reversed"),
    ("t5", "c4", "2026-06-03 23:59:59.999+00", 250.50, 6011, "success"),
]
USAGE = [("u1", "2026-06-01 10:00+00", "2026-06-01 11:00+00"), ("u2", "2026-06-02 10:00+00", "2026-06-02 09:00+00")]
TICKETS = [("k1", "2026-06-02 12:00+00")]

# Ожидание посчитано вручную по строкам выше (см. комментарии в отчёте аудита).
EXPECTED_DAILY = {
    date(2026, 6, 1): dict(payments_total=7, payments_ok=6, payments_failed=1, payments_refunded=0,
                           revenue_kop=189400, bad_amount=0, bad_status=0, orphan_payments=0, dup_charges=1,
                           subs_started=1, subs_ended=0, active_end=4, tx_count=3, tx_ok_kop=150000,
                           unknown_mcc=1, null_mcc=1, usage_count=1, usage_bad=0, tickets=0),
    date(2026, 6, 2): dict(payments_total=4, payments_ok=3, payments_failed=0, payments_refunded=1,
                           revenue_kop=94700, bad_amount=0, bad_status=0, orphan_payments=0, dup_charges=1,
                           subs_started=0, subs_ended=1, active_end=3, tx_count=1, tx_ok_kop=0,
                           unknown_mcc=0, null_mcc=0, usage_count=1, usage_bad=1, tickets=1),
    date(2026, 6, 3): dict(payments_total=3, payments_ok=2, payments_failed=0, payments_refunded=0,
                           revenue_kop=10000, bad_amount=1, bad_status=1, orphan_payments=1, dup_charges=0,
                           subs_started=0, subs_ended=1, active_end=2, tx_count=1, tx_ok_kop=25050,
                           unknown_mcc=0, null_mcc=0, usage_count=0, usage_bad=0, tickets=0),
}
# Отмены в фикстуре старше недели (s2 — 23 дня, s5 — 63 дня), поэтому все корзины срока жизни нулевые.
AGE_COLUMNS = ["ends_invalid", *(f"ends_age{k}" for k in range(7))]
for _row in EXPECTED_DAILY.values():
    _row.update({c: 0 for c in AGE_COLUMNS})
EXPECTED_CHANNELS = {  # (day, channel): payments_ok, revenue_kop, subs_started, subs_ended, active_end
    (date(2026, 6, 1), "organic"): (4, 104600, 0, 0, 2),
    (date(2026, 6, 1), "partner_telecom"): (1, 49900, 0, 0, 1),
    (date(2026, 6, 1), source.NO_CHANNEL): (1, 34900, 1, 0, 1),
    (date(2026, 6, 2), "organic"): (2, 59800, 0, 0, 2),
    (date(2026, 6, 2), "partner_telecom"): (0, 0, 0, 1, 0),
    (date(2026, 6, 2), source.NO_CHANNEL): (1, 34900, 0, 0, 1),
    (date(2026, 6, 3), "organic"): (1, 0, 0, 1, 1),
    (date(2026, 6, 3), "partner_telecom"): (0, 0, 0, 0, 0),
    (date(2026, 6, 3), source.NO_CHANNEL): (0, 0, 0, 0, 1),
}


def _insert(connection):
    from sqlalchemy import text
    run = lambda sql, rows: connection.execute(text(sql.format(s=SCHEMA)), rows) if rows else None  # noqa: E731
    run("insert into {s}.clients (client_id, registered_at, region_code, time_zone, birth_year, "
        "acquisition_channel, kyc_level) values (:id, '2024-01-10', 77, 'Europe/Moscow', 1990, :ch, 1)",
        [dict(id=uid(c), ch=ch) for c, ch in CLIENTS])
    run("insert into {s}.subscriptions values (:id, :owner, :tariff, :start, :end, false, null, :reason)",
        [dict(id=uid(i), owner=uid(o), tariff=t, start=a, end=b, reason=r) for i, o, t, a, b, r in SUBSCRIPTIONS])
    run("insert into {s}.subscription_members values (:sid, :cid, '2026-05-02', null)",
        [dict(sid=uid(s), cid=uid(c)) for s, c in MEMBERS])
    run("insert into {s}.tariffs values (:id, :name, :fee, 0.01, 3, :a, :b)",
        [dict(id=i, name=n, fee=f, a=a, b=b) for i, n, f, a, b in TARIFFS])
    run("insert into {s}.payments values (:id, :sid, :at, :amount, :status, 'card')",
        [dict(id=uid(i), sid=uid(s), at=at, amount=a, status=st) for i, s, at, a, st in PAYMENTS])
    run("insert into {s}.transactions values (:id, :cid, :at, :amount, :mcc, null, 'app', :status)",
        [dict(id=uid(i), cid=uid(c), at=at, amount=a, mcc=m, status=st) for i, c, at, a, m, st in TRANSACTIONS])
    run("insert into {s}.service_usage values (:id, :cid, 1, :a, :b, 'ios')",
        [dict(id=uid(i), cid=uid("c1"), a=a, b=b) for i, a, b in USAGE])
    run("insert into {s}.support_tickets values (:id, :cid, :at, null, 'billing', 'текст')",
        [dict(id=uid(i), cid=uid("c1"), at=at) for i, at in TICKETS])


@pytest.fixture(scope="module")
def pg():
    from sqlalchemy import create_engine, text
    settings = replace(load_settings(), dsn=DSN, schema=SCHEMA)
    admin = create_engine(DSN)
    with admin.begin() as connection:
        for statement in filter(str.strip, DDL.split(";")):
            connection.execute(text(statement))
        _insert(connection)
    engine = get_engine(settings)  # как в программе: сессия в UTC, тайм-аут запроса
    yield SimpleNamespace(settings=settings, engine=engine, admin=admin)
    engine.dispose()
    with admin.begin() as connection:
        connection.execute(text(f"drop schema {SCHEMA} cascade"))
    admin.dispose()


def _as_dict(daily: pd.DataFrame, channels: pd.DataFrame):
    facts = {r["day"]: {c: int(r[c]) for c in source.STORED_COLUMNS} for r in daily.to_dict("records")}
    split = {(r["day"], r["channel"]): tuple(int(r[c]) for c in source.CHANNEL_COLUMNS)
             for r in channels.to_dict("records")}
    return facts, split


def test_load_range_matches_hand_count(pg):
    facts, split = _as_dict(*source.load_range(pg.engine, pg.settings, FIRST, LAST))
    assert facts == EXPECTED_DAILY
    assert split == EXPECTED_CHANNELS


def test_session_time_zone_does_not_move_days(pg):
    from sqlalchemy import create_engine
    moscow = create_engine(DSN, connect_args={"options": "-c timezone=Europe/Moscow"})
    try:
        assert _as_dict(*source.load_range(moscow, pg.settings, FIRST, LAST)) == \
            _as_dict(*source.load_range(pg.engine, pg.settings, FIRST, LAST))
    finally:
        moscow.dispose()


def test_events_at_next_midnight_do_not_change_the_report(pg):
    """Отчёт за D видит данные строго до D 00:00 UTC: события ровно в полночь — уже следующий день."""
    from sqlalchemy import text
    before = _as_dict(*source.load_range(pg.engine, pg.settings, FIRST, LAST))
    midnight = "2026-06-04 00:00:00+00"
    extra = dict(p=uid("late-p"), s=uid("late-s"), t=uid("late-t"), u=uid("late-u"), k=uid("late-k"),
                 c=uid("c1"), s1=uid("s1"), at=midnight)
    statements = [
        "insert into {s}.payments values (:p, :s1, :at, 299, 'success', 'card')",
        "insert into {s}.subscriptions values (:s, :c, 1, :at, null, false, null, null)",
        "update {s}.subscriptions set ended_at = :at where subscription_id = :s1",  # отмена ровно в полночь
        "insert into {s}.transactions values (:t, :c, :at, 10, 9999, null, 'app', 'success')",
        "insert into {s}.service_usage values (:u, :c, 1, :at, :at, 'ios')",
        "insert into {s}.support_tickets values (:k, :c, :at, null, 'billing', 'текст')",
    ]
    with pg.admin.begin() as connection:
        for sql in statements:
            connection.execute(text(sql.format(s=SCHEMA)), extra)
    try:
        assert _as_dict(*source.load_range(pg.engine, pg.settings, FIRST, LAST)) == before
        # Следующий день их уже видит: это проверка, что вставка вообще сработала.
        next_day = _as_dict(*source.load_range(pg.engine, pg.settings, date(2026, 6, 4), date(2026, 6, 4)))[0]
        assert next_day[date(2026, 6, 4)]["payments_ok"] == 1 and next_day[date(2026, 6, 4)]["subs_ended"] == 1
    finally:
        with pg.admin.begin() as connection:
            for table, key in (("payments", "payment_id"), ("subscriptions", "subscription_id"),
                               ("transactions", "transaction_id"), ("service_usage", "usage_id"),
                               ("support_tickets", "ticket_id")):
                connection.execute(text(f"delete from {SCHEMA}.{table} where {key} = any(:ids)"),
                                   {"ids": [extra[k] for k in ("p", "s", "t", "u", "k")]})
            connection.execute(text(f"update {SCHEMA}.subscriptions set ended_at = null "
                                    "where subscription_id = :s1"), extra)


def test_empty_range_is_explicit_zeros(pg):
    daily, channels = source.load_range(pg.engine, pg.settings, date(2026, 7, 1), date(2026, 7, 2))
    assert len(daily) == 2
    assert (daily.drop(columns=["day", "active_end"]) == 0).all().all()
    assert list(daily["active_end"]) == [2, 2]                      # s1 и s3 действуют
    assert channels.groupby("day")["active_end"].sum().tolist() == [2, 2]


def test_tariff_overlap_is_seen_after_loading(pg, tmp_path):
    conn = store.connect(tmp_path / "t.sqlite")
    source._write_tariffs(conn, source.load_tariffs(pg.engine, pg.settings))
    w = SimpleNamespace(tariffs=source.read_tariffs(conn))
    assert checks.check_tariffs(w, date(2026, 3, 20)).status == checks.WARN
    assert checks.check_tariffs(w, date(2026, 6, 1)).status == checks.OK
    conn.close()


def test_loader_end_to_end_through_sqlite(pg, tmp_path):
    """Loader: дозагрузка кусками, запись в SQLite и чтение обратно дают те же числа."""
    settings = replace(pg.settings, db_path=tmp_path / "p.sqlite")
    conn = store.connect(settings.db_path)
    loader = source.Loader(conn, settings)
    try:
        assert loader.ensure_facts(FIRST, LAST) == 3
        assert loader.ensure_facts(FIRST, LAST) == 0                 # второй раз в базу не идём
        facts = source.read_facts(conn, FIRST, LAST)
        for day, expected in EXPECTED_DAILY.items():
            assert {c: int(facts.at[day, c]) for c in source.STORED_COLUMNS} == expected
        changed, tariffs_changed = loader.refresh_window(FIRST, LAST)
        assert changed == [] and tariffs_changed                     # тарифов до refresh в кэше не было
    finally:
        loader.close()
        conn.close()


def _temporary(pg, payments=(), subscriptions=()):
    """Вставить строки на время теста; вернуть функцию удаления."""
    from sqlalchemy import text
    with pg.admin.begin() as connection:
        for i, s, at, amount, status in payments:
            connection.execute(text(f"insert into {SCHEMA}.payments values (:id, :sid, :at, :amount, :status, 'card')"),
                               dict(id=uid(i), sid=uid(s), at=at, amount=amount, status=status))
        for i, start, end in subscriptions:
            connection.execute(text(f"insert into {SCHEMA}.subscriptions values (:id, :owner, 1, :a, :b, false, null, null)"),
                               dict(id=uid(i), owner=uid("c1"), a=start, b=end))

    def cleanup():
        with pg.admin.begin() as connection:
            connection.execute(text(f"delete from {SCHEMA}.payments where payment_id = any(:ids)"),
                               {"ids": [uid(p[0]) for p in payments]})
            connection.execute(text(f"delete from {SCHEMA}.subscriptions where subscription_id = any(:ids)"),
                               {"ids": [uid(s[0]) for s in subscriptions]})
    return cleanup


def test_duplicate_charges_follow_seminar3_boundaries(pg):
    """С3 и проверка на учебной базе (same20): одна подписка, одна сумма, разрыв строго меньше 20 минут."""
    rows = [
        ("d1a", "s1", "2026-06-10 10:00:00+00", 101, "success"), ("d1b", "s1", "2026-06-10 10:19:59+00", 101, "success"),  # 19:59 — повтор
        ("d2a", "s1", "2026-06-10 10:00:00+00", 102, "success"), ("d2b", "s1", "2026-06-10 10:20:00+00", 102, "success"),  # 20:00 — нет
        ("d3a", "s1", "2026-06-10 10:00:00+00", 103, "success"), ("d3b", "s1", "2026-06-10 10:20:01+00", 103, "success"),  # 20:01 — нет
        ("d4a", "s1", "2026-06-10 11:00+00", 104, "success"), ("d4b", "s1", "2026-06-10 11:10+00", 104, "success"),
        ("d4c", "s1", "2026-06-10 11:20+00", 104, "success"),                                                         # три подряд — 2
        ("d5a", "s1", "2026-06-10 12:00+00", 105, "failed"), ("d5b", "s1", "2026-06-10 12:05+00", 105, "success"),    # после отказа — нет
        ("d6a", "s1", "2026-06-10 13:00+00", 106, "success"), ("d6x", "s1", "2026-06-10 13:05+00", 107, "success"),
        ("d6b", "s1", "2026-06-10 13:10+00", 106, "success"),                                                         # другой номинал между — 1
        ("d7a", "s1", "2026-06-10 14:00+00", 109, "success"), ("d7b", "s1", "2026-06-10 14:00+00", 109, "success"),   # одновременно — 1
        ("d8a", "s1", "2026-06-10 23:50+00", 108, "success"), ("d8b", "s1", "2026-06-11 00:05+00", 108, "success"),   # через полночь — 1 за 11.06
    ]
    cleanup = _temporary(pg, payments=rows)
    try:
        both = _as_dict(*source.load_range(pg.engine, pg.settings, date(2026, 6, 10), date(2026, 6, 11)))[0]
        assert both[date(2026, 6, 10)]["dup_charges"] == 5
        assert both[date(2026, 6, 11)]["dup_charges"] == 1
        # Диапазон с 11.06: первую половину пары через полночь берём из запаса в 20 минут до начала.
        alone = _as_dict(*source.load_range(pg.engine, pg.settings, date(2026, 6, 11), date(2026, 6, 11)))[0]
        assert alone[date(2026, 6, 11)]["dup_charges"] == 1
    finally:
        cleanup()


def test_week_churn_follows_seminar5_boundaries(pg):
    """С5: база — активные на начало S; в числителе только её отмены до D. Проверка на краях периода."""
    from sqlalchemy import text
    from prime import verify
    from prime.window import new_cancellations
    week = [date(2026, 6, 21) + timedelta(days=i) for i in range(7)]   # отчёт 28.06: S = 21.06, D = 28.06
    subs = [
        ("w_open_at_s", "2026-06-21 00:00:00+00", "2026-06-23 10:00+00"),     # оформлена ровно в S — не база
        ("w_end_at_s", "2026-06-20 23:59:59+00", "2026-06-21 00:00:00+00"),   # отмена ровно в S — база, отмена в периоде
        ("w_end_at_d", "2026-06-10 10:00+00", "2026-06-28 00:00:00+00"),      # отмена ровно в D — в период не входит
        ("w_same_day", "2026-06-25 10:00+00", "2026-06-25 18:00+00"),         # отмена в день оформления — не база
        ("w_cohort", "2026-06-15 10:00+00", "2026-06-24 10:00+00"),           # обычная отмена из базы
        ("w_invalid", "2026-06-22 05:00+00", "2026-06-21 12:00+00"),          # отмена раньше оформления — не база
    ]
    cleanup = _temporary(pg, subscriptions=subs)
    try:
        daily, _ = source.load_range(pg.engine, pg.settings, date(2026, 6, 20), week[-1])
        facts = daily.set_index("day")
        assert facts.at[date(2026, 6, 21), "ends_age1"] == 1 and facts.at[date(2026, 6, 21), "ends_invalid"] == 1
        assert facts.at[date(2026, 6, 25), "ends_age0"] == 1 and facts.at[date(2026, 6, 23), "ends_age2"] == 1
        ended = int(facts.loc[week, "subs_ended"].sum())
        new = new_cancellations(facts, week)
        base = int(facts.at[date(2026, 6, 20), "active_end"])
        assert (ended, new, base) == (5, 3, 5)          # база: s1, s3, w_end_at_s, w_end_at_d, w_cohort
        start, end = source.bounds(week[0], week[-1])
        with pg.engine.connect() as connection:
            direct = connection.execute(text(verify.Q_COHORT.format(s=SCHEMA)), {"start": start, "end": end}).mappings().one()
        assert (direct["base"], direct["cohort_ended"]) == (base, ended - new)   # другой путь — тот же ответ
        assert (ended - new) / base == pytest.approx(2 / 5)                      # прежняя формула дала бы 5 / 5
    finally:
        cleanup()


def test_old_cache_gets_ages_only_where_counts_match(pg, tmp_path):
    """Старый кэш без срока жизни отмен: дополняем совпавшие дни, расхождение оставляем NULL (не ноль)."""
    settings = replace(pg.settings, db_path=tmp_path / "old.sqlite")
    conn = store.connect(settings.db_path)
    loader = source.Loader(conn, settings)
    try:
        loader.ensure_facts(FIRST, LAST)
        nulls = ", ".join(f"{c}=null" for c in AGE_COLUMNS)
        with store.transaction(conn):
            conn.execute(f"update daily_facts set {nulls}")
            conn.execute("update daily_facts set subs_ended = subs_ended + 1 where day = ?", (LAST.isoformat(),))
        loader.ensure_facts(FIRST, LAST)
        facts = source.read_facts(conn, FIRST, LAST)
        assert facts.loc[[FIRST, date(2026, 6, 2)], AGE_COLUMNS].eq(0).all().all()
        assert facts.loc[LAST, AGE_COLUMNS].isna().all()
    finally:
        loader.close()
        conn.close()


def test_verify_compares_the_s5_week_with_a_direct_query(pg, tmp_path):
    """prime verify: база и отмены из базы за неделю из кэша сходятся с прямым запросом к подпискам."""
    from prime import verify
    subs = [("v_end_at_s", "2026-06-20 23:59:59+00", "2026-06-21 00:00:00+00"),
            ("v_new", "2026-06-22 10:00+00", "2026-06-24 10:00+00"),
            ("v_cohort", "2026-06-15 10:00+00", "2026-06-26 10:00+00")]
    cleanup = _temporary(pg, subscriptions=subs)
    settings = replace(pg.settings, db_path=tmp_path / "v.sqlite")
    conn = store.connect(settings.db_path)
    loader = source.Loader(conn, settings)
    try:
        loader.ensure_facts(date(2026, 6, 20), date(2026, 6, 27))
        lines = {x.what: x for x in verify.verify_day(pg.engine, conn, settings, date(2026, 6, 28))}
        assert (lines["База на начало недели (С5)"].ours, lines["База на начало недели (С5)"].source) == (4, 4)
        assert (lines["Отмены из базы за неделю (С5)"].ours, lines["Отмены из базы за неделю (С5)"].source) == (2, 2)
        assert all(x.ok for x in lines.values()), [x for x in lines.values() if not x.ok]
        # Базовый день не загружен: строк С5 нет, но и падения нет.
        with store.transaction(conn):
            conn.execute("delete from daily_facts where day = '2026-06-20'")
        lines = {x.what for x in verify.verify_day(pg.engine, conn, settings, date(2026, 6, 28))}
        assert "База на начало недели (С5)" not in lines
    finally:
        loader.close()
        conn.close()
        cleanup()

"""Локальное хранилище — SQLite в data/prime.sqlite.

Здесь три группы таблиц:

* сырьё по дням: daily_facts, daily_channel, tariffs, fx_rates, index_history —
  то, что загружено из учебной базы и внешних API;
* результаты отчёта: report_* — по одной записи на дату отчёта;
* служебное: outbox (сообщения в Telegram), runs (журнал запусков), state (replay).

У каждой таблицы есть первичный ключ, поэтому повторная обработка дня
заменяет строки, а не дописывает новые. Результаты дня пишутся одной
транзакцией вместе с отметкой replay: упал посередине — не записалось ничего.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
create table if not exists daily_facts ( #Дневные бизнес-показатели
    day               text primary key,
    payments_total    integer not null,
    payments_ok       integer not null,
    payments_failed   integer not null,
    payments_refunded integer not null,
    revenue_kop       integer not null,
    bad_amount        integer not null,
    bad_status        integer not null,
    orphan_payments   integer not null,
    dup_charges       integer not null,
    subs_started      integer not null,
    subs_ended        integer not null,
    active_end        integer not null,
    tx_count          integer not null,
    tx_ok_kop         integer not null,
    usage_count       integer not null,
    usage_bad         integer not null,
    tickets           integer not null,
    loaded_at         text not null
);
create table if not exists daily_channel ( #Показатели по каналам
    day          text not null,
    channel      text not null,
    payments_ok  integer not null,
    revenue_kop  integer not null,
    subs_started integer not null,
    subs_ended   integer not null,
    active_end   integer not null,
    primary key (day, channel)
);
create table if not exists tariffs (#История тарифов
    tariff_id   integer not null,
    tariff_name text,
    monthly_fee real,
    valid_from  text not null,
    valid_to    text not null,
    primary key (tariff_id, valid_from)
);
create table if not exists fx_rates ( #Курсы валют
    on_date  text not null,
    currency text not null,
    cbr_date text not null,
    rate     real not null,
    primary key (on_date, currency)
);
create table if not exists index_history (#Индекс Мосбиржи
    ticker     text not null,
    trade_date text not null,
    close      real not null,
    primary key (ticker, trade_date)
);
create table if not exists fetch_log ( #История загрузки данных
    source     text not null,
    day        text not null,
    fetched_at text not null,
    primary key (source, day)
);
create table if not exists reports ( #Готовые текстовые отчёты
    report_date  text primary key,
    day          text not null,
    mode         text not null,
    reliable     integer not null,
    text         text not null,
    created_at   text not null
);
create table if not exists report_metrics (#Рассчитанные метрики
    report_date text not null,
    period      text not null,
    metric      text not null,
    value       real,
    prev_value  real,
    reliable    integer not null,
    primary key (report_date, period, metric)
);
create table if not exists report_checks (#Проверки качества данных
    report_date text not null,
    check_name  text not null,
    title       text not null,
    status      text not null,
    value       text,
    threshold   text,
    message     text,
    primary key (report_date, check_name)
);
create table if not exists report_factors (#Факторный анализ
    report_date text not null,
    model       text not null,
    position    integer not null,
    step        text not null,
    value       real not null,
    primary key (report_date, model, position)
);
create table if not exists report_anomalies (#Обнаруженные аномалии
    report_date    text not null,
    rule           text not null,
    title          text not null,
    kind           text not null,
    day            text not null,
    value          real,
    expected       real,
    lower          real,
    upper          real,
    fired          integer not null,
    status         text not null,
    incident_start text,
    message        text,
    primary key (report_date, rule)
);
create table if not exists report_external (#Внешние показатели в отчёте
    report_date text not null,
    item        text not null,
    value       real,
    prev_value  real,
    note        text,
    primary key (report_date, item)
);
create table if not exists outbox ( #Очередь сообщений Telegram
    key         text primary key,
    report_date text not null,
    kind        text not null,
    text        text not null,
    photo       text,
    status      text not null,
    created_at  text not null,
    sent_at     text,
    error       text
);
create table if not exists runs ( #История запусков программы
    run_id      integer primary key autoincrement,
    command     text not null,
    report_date text,
    started_at  text not null,
    finished_at text,
    status      text not null,
    error       text
);
create table if not exists state ( #Состояние системы и replay
    key   text primary key,
    value text not null
);
"""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection: #подключение к SQLite и подготовка
    db_path.parent.mkdir(parents=True, exist_ok=True)#Путь к файлу локальной базы
    # isolation_level=None: транзакции открываем сами (см. transaction), без неявных BEGIN.
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row # можно обращаться не через кортеж а по названию столбца 
    conn.execute("pragma journal_mode=wal")  # дашборд читает, пока replay пишет, Write-Ahead Logging, специальный режим журналирования SQLite
    conn.executescript(SCHEMA)
    return conn #После этого другие модули могут выполнять SQL-запросы через объект conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Всё внутри — одна транзакция: либо целиком, либо ничего.""" #Транзакция — группа операций с базой данных, которая рассматривается как единое целое
    conn.execute("begin")
    try:
        yield conn #Всё, что находится внутри блока with(из декоратора), выполняется в момент, когда функция transaction() приостановлена на строке yield conn
    except BaseException:
        conn.rollback() #Отменяет изменения транзакции
        raise
    else:
        conn.commit() # Подтверждает изменения


def get_state(conn: sqlite3.Connection, key: str) -> str | None: # key - название параметра, который необходимо найти
    row = conn.execute("select value from state where key = ?", (key,)).fetchone() # Возвращает одну найденную строку или None, если подходящих записей нет.
    return row["value"] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "insert into state (key, value) values (?, ?) "
        "on conflict (key) do update set value = excluded.value", # excluded.value - значение, которое мы пытались вставить через INSERT, но возник конфликт первичного ключа - Вместо создания дубликата мы обновляем существующую запись этим новым значением
        (key, value),
    )


def last_done(conn: sqlite3.Connection) -> date | None:
    value = get_state(conn, "replay_last_done") # Она определяет последнюю успешно обработанную дату
    #Replay — последовательное воспроизведение исторических данных, имитирующее ежедневную работу системы мониторинга.
    return date.fromisoformat(value) if value else None


def backup(conn: sqlite3.Connection, folder: Path) -> Path:
    """Копия всего хранилища в backups/prime-ГГГГММДД-ЧЧММСС.sqlite.

    sqlite3.backup копирует согласованный снимок даже в режиме WAL и пока дашборд читает.
    """
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"prime-{datetime.now():%Y%m%d-%H%M%S}.sqlite"
    target = sqlite3.connect(path)
    try:
        conn.backup(target)
    finally:
        target.close() # Блок finally выполняется независимо от того, успешно завершилось копирование или возникла ошибка
    return path


def reset_replay(conn: sqlite3.Connection, first: date, last: date) -> int:
    """Вернуть replay к началу: следующий запуск снова возьмёт первую дату учебной истории.

    Из outbox убираются сообщения за даты отчёта first…last, иначе при повторном
    прогоне они считались бы уже отправленными. Журнал запусков (runs) не трогаем.
    """
    with transaction(conn):
        conn.execute("delete from state where key = 'replay_last_done'")
        cursor = conn.execute("delete from outbox where report_date between ? and ?",
                              (first.isoformat(), last.isoformat()))
    return cursor.rowcount #Функция возвращает количество удалённых записей из outbox


def run_started(conn: sqlite3.Connection, command: str, report_date: date | None) -> int:
    with transaction(conn):
        cursor = conn.execute(
            "insert into runs (command, report_date, started_at, status) values (?, ?, ?, 'running')",
            (command, report_date.isoformat() if report_date else None, now()),
        )
    return int(cursor.lastrowid) # озвращает идентификатор только что добавленной строки.

#Когда программа завершает работу, она обновляет уже созданную запись. Добавляется время окончания, итоговый статус и информация об ошибке, если она произошла.
def run_finished(conn: sqlite3.Connection, run_id: int, status: str, error: str | None = None) -> None:
    with transaction(conn):
        conn.execute(
            "update runs set finished_at = ?, status = ?, error = ? where run_id = ?",
            (now(), status, error, run_id),
        )


def run_set_date(conn: sqlite3.Connection, run_id: int, report_date: date) -> None:
    with transaction(conn):
        conn.execute("update runs set report_date = ? where run_id = ?", (report_date.isoformat(), run_id))

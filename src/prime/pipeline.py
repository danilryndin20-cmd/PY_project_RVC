"""Один день мониторинга: загрузка → проверки → метрики → аномалии → запись → отправка.

Порядок записи — главное место надёжности:

1. всё считается в памяти;
2. результаты дня, сообщения для Telegram (outbox) и отметка replay пишутся
   ОДНОЙ транзакцией SQLite: упали посередине — не записалось ничего, следующий
   запуск сделает день заново, без частичных результатов;
3. только после фиксации сообщения из outbox уходят в Telegram. Ключ сообщения
   (сводка за дату, тревога по инциденту) уникален: повторный запуск того же дня
   не создаёт новых сообщений, а неотправленные из-за сбоя сети уйдут при следующем запуске.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from prime import anomalies, charts, external, factor, metrics, report, store, telegram
from prime import checks as quality
from prime.config import Settings
from prime.markup import plain
from prime.source import Loader, read_channels, read_facts, read_tariffs
from prime.window import Window

log = logging.getLogger(__name__)#Создаём логгер текущего модуля, имя которого при обычном импорте будет

CHART_CAPTION = "Факторный анализ выручки: неделя к неделе"


class OutOfHistory(Exception):#дата вне учебной истории
    pass


@dataclass
class DayResult:#Контейнер всех результатов обработки дня
    window: Window
    checks: list[quality.Check]
    rows: list[dict]#Рассчитанные метрики
    evaluations: list[anomalies.Evaluation]#Результаты проверки правил аномалий
    alerts: list[anomalies.Alert]
    week_ok: bool#	Допустимо ли недельное сравнение
    waterfall: factor.Waterfall
    channels: pd.DataFrame#Изменение выручки по каналам
    ctx: external.ExternalContext
    summary: str
    markdown: str
    chart: Path | None
    alert_charts: dict[str, Path] = field(default_factory=dict)  # ключ тревоги → график, по умолчанию для каждого нового объекта DayResult будет создан отдельный пустой словарь

    @property
    def report_date(self) -> date:
        return self.window.report_date


def window_bounds(settings: Settings, report_date: date) -> tuple[date, date]:#Определение необходимого периода данных
    day = report_date - timedelta(days=1)
    return max(settings.first_day, day - timedelta(days=settings.lookback_days)), day


def check_date(settings: Settings, report_date: date) -> None:#Проверка допустимости даты отчёта
    day = report_date - timedelta(days=1)
    if day < settings.first_day or report_date > settings.last_report_date:
        raise OutOfHistory(
            f"Дата отчёта {report_date} вне учебной истории: допустимо "
            f"{settings.first_day + timedelta(days=1)} … {settings.last_report_date}"
        )


def compute(conn: sqlite3.Connection, settings: Settings, loader: Loader, report_date: date,#Выполнение аналитических расчётов
            use_external: bool = True, sent_keys: set[str] | None = None,
            alert_charts: bool = True) -> DayResult:
    check_date(settings, report_date)
    first, day = window_bounds(settings, report_date) #Проверяем дату и определяем период
    loader.ensure_facts(first, day)
    loader.ensure_tariffs()#Загружаем недостающие данные в SQLite

    w = Window(settings, report_date, read_facts(conn, first, day), read_channels(conn, first, day), read_tariffs(conn))#Собираем данные для анализа в один объект
    f = w.facts.loc[day]
    log.info("Отчёт на %s: анализируем %s; платежей %d, транзакций %d, сессий %d, отмен %d",
             report_date, day, f["payments_total"], f["tx_count"], f["usage_count"], f["subs_ended"])

    results = quality.run_checks(w, day)#Проверяем качество данных
    log.info("Проверки: %s", ", ".join(f"{c.name}={c.status}" for c in results))
    reliable = w.reliable(day)
    week_ok = quality.week_is_reliable(w, day)

    rows = metrics.build(w)#Рассчитываем дневные и недельные метрики
    for r in rows:
        r["reliable"] = reliable if r["period"] == "day" else week_ok
    wf = factor.week_abc(w)
    channels = factor.week_channels(w)#Объясняем изменение выручки
    log.info("Факторы недели: %s", ", ".join(f"{name}={value:,.0f}" for name, value in wf.steps))

    ctx = external.context(conn, settings, day) if use_external else external.ExternalContext(
        enabled=False, errors=["внешние данные не запрашивались (--no-external)"])

    evaluations = anomalies.evaluate_all(w)#Проверяем правила и создаём тревоги
    log.info("Правила: %s", ", ".join(f"{e.rule.name}={e.status}" for e in evaluations))
    alerts = anomalies.data_alerts(w, results) + anomalies.business_alerts(w, evaluations, ctx)

    sent_keys = sent_keys or set()
    new_alerts = [a for a in alerts if a.key not in sent_keys]
    open_incidents = [a for a in alerts if a.key in sent_keys and a.kind == "business"]#ключ бизнес-тревоги входит дата начала инцидента, а не дата текущего отчёта
    summary_text = report.summary(w, rows, results, wf, week_ok, ctx, new_alerts, open_incidents)#Формируем краткий отчёт

    chart = None
    if week_ok:
        chart = charts.save_waterfall(wf, settings.reports_dir / f"{report_date}-waterfall.png")
    # График к каждой новой бизнес-тревоге: показатель на фоне обычного диапазона за 5 недель.
    # Продолжающимся инцидентам сообщение не нужно — и график тоже. В backfill не рисуем (долго и незачем).
    drawn = {}
    if alert_charts:
        rules = {r.name: r for r in settings.rules}
        for a in new_alerts:
            if a.kind == "business" and a.name in rules:
                rule = rules[a.name]
                drawn[a.key] = charts.save_alert(anomalies.history(w, rule, day), rule.title, rule.metric, a.start,
                                                 settings.reports_dir / f"{report_date}-{rule.name}.png")
    md = report.markdown(w, summary_text, alerts, results, rows, evaluations, wf, channels)
    return DayResult(w, results, rows, evaluations, alerts, week_ok, wf, channels, ctx, summary_text, md, chart,
                     drawn)

#На вход поступает подключение к SQLite, на выходе — множество ключей сообщений из таблицы outbox
def outbox_keys(conn: sqlite3.Connection) -> set[str]:
    return {r["key"] for r in conn.execute("select key from outbox")}
#Эти ключи впоследствии передаются в compute(), чтобы отличать новые тревоги от продолжающихся инцидентов.

#Задача функции — распределить содержимое DayResult по таблицам SQLite
def save(conn: sqlite3.Connection, result: DayResult, mode: str, *, enqueue: bool, telegram_on: bool,
         mark_replay: bool, crash: bool = False) -> None:
    """Записать результаты дня одной транзакцией."""
    d = result.report_date.isoformat()
    w = result.window
    with store.transaction(conn): #Все перечисленные операции происходят внутри одной транзакции.
        for table in ("report_metrics", "report_checks", "report_factors", "report_anomalies", "report_external"):
            conn.execute(f"delete from {table} where report_date = ?", (d,)) #В начале транзакции удаляем предыдущие аналитические результаты за ту же дату
        conn.execute(
            "insert into reports (report_date, day, mode, reliable, text, created_at) values (?, ?, ?, ?, ?, ?) "
            "on conflict (report_date) do update set day = excluded.day, mode = excluded.mode, "
            "reliable = excluded.reliable, text = excluded.text, created_at = excluded.created_at",
            (d, w.day.isoformat(), mode, int(w.reliable(w.day)), plain(result.summary), store.now()),
        )
        conn.executemany(
            "insert into report_metrics (report_date, period, metric, value, prev_value, reliable) values (?, ?, ?, ?, ?, ?)",
            [(d, r["period"], r["metric"], _f(r["value"]), _f(r["prev_value"]), int(r["reliable"])) for r in result.rows],
        )
        conn.executemany(
            "insert into report_checks (report_date, check_name, title, status, value, threshold, message) "
            "values (?, ?, ?, ?, ?, ?, ?)",
            [(d, c.name, c.title, c.status, c.value, c.threshold, c.message) for c in result.checks],
        )
        factor_rows = [(d, "week_abc", i, step, float(v)) for i, (step, v) in enumerate(result.waterfall.rows())]
        factor_rows += [(d, "channel", i, r["channel"], float(r["delta"])) for i, r in enumerate(result.channels.to_dict("records"))]
        conn.executemany(
            "insert into report_factors (report_date, model, position, step, value) values (?, ?, ?, ?, ?)", factor_rows
        )
        starts = {a.name: a.start.isoformat() for a in result.alerts if a.kind == "business"}
        texts = {a.name: plain(a.text) for a in result.alerts if a.kind == "business"}
        conn.executemany(
            "insert into report_anomalies (report_date, rule, title, kind, day, value, expected, lower, upper, "
            "fired, status, incident_start, message) values (?, ?, ?, 'business', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(d, e.rule.name, e.rule.title, e.day.isoformat(), _f(e.value), _f(e.expected), _f(e.lower), _f(e.upper),
              int(e.fired), e.status, starts.get(e.rule.name), texts.get(e.rule.name, e.note)) for e in result.evaluations],
        )
        conn.executemany(
            "insert into report_anomalies (report_date, rule, title, kind, day, fired, status, incident_start, message) "
            "values (?, ?, ?, 'data', ?, 1, 'fired', ?, ?)",
            [(d, f"data:{a.name}", a.title, w.day.isoformat(), a.start.isoformat(), plain(a.text))
             for a in result.alerts if a.kind == "data"],
        )
        conn.executemany(
            "insert into report_external (report_date, item, value, prev_value, note) values (?, ?, ?, ?, ?)",
            [(d, i.item, i.value, i.prev_value, i.note) for i in result.ctx.items]
            + [(d, "error", None, None, e) for e in result.ctx.errors],
        )
        if enqueue:
            status = "pending" if telegram_on else "local"
            messages = [(f"summary:{d}", "summary", result.summary, str(result.chart) if result.chart else None)]
            messages += [(a.key, a.kind, a.text, str(result.alert_charts[a.key]) if a.key in result.alert_charts else None)
                         for a in result.alerts]
            conn.executemany(
                "insert into outbox (key, report_date, kind, text, photo, status, created_at) values (?, ?, ?, ?, ?, ?, ?) "
                "on conflict (key) do nothing",  # уже было — не дублируем
                [(key, d, kind, text, photo, status, store.now()) for key, kind, text, photo in messages],
            )
        if crash:
            raise RuntimeError("учебный сбой: результаты дня записаны в транзакцию, но она не зафиксирована")
        if mark_replay:
            store.set_state(conn, "replay_last_done", d)
    log.info("Результаты за %s записаны (%s)%s", d, mode, ", отметка replay обновлена" if mark_replay else "")


def _f(v) -> float | None:#Она преобразует числовые показатели в обычный Python float, а отсутствующие значения — в None
    try:
        return None if v is None or pd.isna(v) else float(v)
    except TypeError:
        return None


def send_one(settings: Settings, kind: str, text: str, photo: str | Path | None) -> None:#Определяет способ отправки одного сообщения
    """Одно сообщение из outbox.

    * Тревога с графиком — одной картинкой, текст тревоги в подписи (лимит подписи 1024 символа).
      Если Telegram отверг картинку (код 400), тревога уходит обычным текстом.
    * Сводка — текстом, под ней каскадная диаграмма. Диаграмма вторична: если она не ушла,
      текст уже доставлен, повторно его не шлём.
    """
    token, chat = settings.telegram_token, settings.telegram_chat_id
    path = Path(photo) if photo and Path(photo).exists() else None
    if path and kind != "summary" and len(plain(text)) <= 1024:
        try:
            telegram.send_photo(token, chat, path, text, html=True)
            return
        except telegram.TelegramError as error:
            if "код 400" not in str(error):
                raise
            log.warning("График не принят Telegram (%s), отправляем тревогу текстом", error)
    telegram.send_message(token, chat, text, html=True)
    if path and kind == "summary":
        try:
            telegram.send_photo(token, chat, path, CHART_CAPTION)
        except telegram.TelegramError as error:
            log.warning("Диаграмма не отправлена: %s", error)


def deliver(conn: sqlite3.Connection, settings: Settings) -> tuple[int, int]: #Перебирает очередь сообщений
    """Отправить сообщения из outbox. Вернуть (отправлено, осталось)."""
    pending = conn.execute(
        "select * from outbox where status = 'pending' "
        "order by report_date, case kind when 'summary' then 0 when 'data' then 1 else 2 end, created_at"
    ).fetchall()
    if not pending:
        return 0, 0 #Сколько сообщений отправили и сколько осталось
    if not settings.telegram_enabled:
        log.warning("Telegram не настроен (TELEGRAM_TOKEN / TELEGRAM_CHAT_ID): %d сообщений ждут", len(pending))
        return 0, len(pending)#Сколько сообщений отправили и сколько осталось
    sent = 0
    for row in pending:
        try:
            send_one(settings, row["kind"], row["text"], row["photo"])
        except telegram.TelegramError as error:
            with store.transaction(conn):
                conn.execute("update outbox set error = ? where key = ?", (str(error), row["key"]))
            log.warning("Не отправлено %s: %s; повторим при следующем запуске", row["key"], error)
            return sent, len(pending) - sent #Сколько сообщений отправили и сколько осталось
        with store.transaction(conn):
            conn.execute("update outbox set status = 'sent', sent_at = ?, error = null where key = ?",
                         (store.now(), row["key"]))
        sent += 1
        log.info("Отправлено в Telegram: %s", row["key"])
    return sent, 0#Сколько сообщений отправили и сколько осталось


def write_local(settings: Settings, result: DayResult) -> Path:
    """Полный отчёт в Markdown — запасной канал без сети."""
    path = settings.reports_dir / f"{result.report_date}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.markdown, encoding="utf-8")
    return path

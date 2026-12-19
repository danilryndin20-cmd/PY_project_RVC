"""Один день мониторинга: загрузка → проверки → метрики → аномалии → запись → отправка.

Порядок записи — главное место надёжности:

1. всё считается в памяти;
2. результаты дня (включая полный текст отчёта в Markdown), сообщения для Telegram (outbox)
   и отметка replay пишутся ОДНОЙ транзакцией SQLite. Фиксация этой транзакции и есть
   момент успеха дня: упали до неё — не записалось ничего, следующий запуск сделает день заново;
3. после фиксации — вторичные выходы: файл reports/<дата>.md (атомарно, через временный файл)
   и отправка outbox в Telegram. Их сбой не откатывает день и не сдвигает replay назад:
   файл восстанавливается из SQLite при следующем запуске (export_missing), а сообщения
   остаются в outbox. Запуск в этом случае завершается кодом 3 («день сохранён, выходы неполные»).

Ключ сообщения (сводка за дату, тревога по инциденту) уникален: повторный запуск того же дня
не создаёт новых сообщений. Текст сводки от очереди не зависит: «новая тревога» или
«продолжается» определяется только историей данных на дату отчёта.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from prime import anomalies, charts, external, factor, metrics, mobile, report, store, telegram
from prime import checks as quality
from prime.config import Settings
from prime.markup import plain
from prime.source import Loader, read_channels, read_facts, read_tariffs
from prime.window import Window

log = logging.getLogger(__name__)

CHART_CAPTION = "Факторный анализ выручки: неделя к неделе"
MAX_ATTEMPTS = 3  # столько раз пробуем отправить сообщение при отказе, потом — failed (см. prime resolve)
UNDELIVERED = ("pending", "unknown", "sending", "failed")


class OutOfHistory(Exception):
    pass


@dataclass
class DayResult:
    window: Window
    checks: list[quality.Check]
    rows: list[dict]
    evaluations: list[anomalies.Evaluation]
    alerts: list[anomalies.Alert]
    week_ok: bool
    waterfall: factor.Waterfall
    channels: pd.DataFrame
    ctx: external.ExternalContext
    summary: str
    markdown: str
    chart: Path | None
    alert_charts: dict[str, Path] = field(default_factory=dict)  # ключ тревоги → график

    @property
    def report_date(self) -> date:
        return self.window.report_date


def window_bounds(settings: Settings, report_date: date) -> tuple[date, date]:
    day = report_date - timedelta(days=1)
    return max(settings.first_day, day - timedelta(days=settings.lookback_days)), day


def check_date(settings: Settings, report_date: date) -> None:
    if report_date <= settings.first_day or report_date > settings.last_report_date:
        raise OutOfHistory(
            f"Дата отчёта {report_date} вне учебной истории: допустимо "
            f"{settings.first_day + timedelta(days=1)} … {settings.last_report_date}"
        )


def compute(conn: sqlite3.Connection, settings: Settings, loader: Loader, report_date: date,
            use_external: bool = True, sent_keys: set[str] | None = None,
            alert_charts: bool = True, live: bool = False, chart_dir: Path | None = None) -> DayResult:
    """Рассчитать день в памяти. Ничего не пишет в отчёты и outbox.

    sent_keys — ключи, уже стоящие в outbox: только чтобы не рисовать заново график к тревоге,
    которую повторно не отправят. На тексты отчёта не влияет.
    alert_charts=False — без картинок вовсе (backfill, бот). chart_dir — куда класть картинки
    (по умолчанию reports/; предпросмотр рисует во временную папку).
    """
    check_date(settings, report_date)
    chart_dir = chart_dir or settings.reports_dir
    first, day = window_bounds(settings, report_date)
    loader.ensure_facts(first, day)
    loader.ensure_tariffs()

    w = Window(settings, report_date, read_facts(conn, first, day), read_channels(conn, first, day), read_tariffs(conn))
    f = w.facts.loc[day]
    log.info("Отчёт на %s: анализируем %s; платежей %d, транзакций %d, сессий %d, отмен %d",
             report_date, day, f["payments_total"], f["tx_count"], f["usage_count"], f["subs_ended"])

    results = quality.run_checks(w, day)
    log.info("Проверки: %s", ", ".join(f"{c.name}={c.status}" for c in results))
    reliable = w.reliable(day)
    week_ok = quality.week_is_reliable(w, day)

    rows = metrics.build(w)
    for r in rows:
        r["reliable"] = reliable if r["period"] == "day" else week_ok
        if r["period"] == "day" and not w.reliable(day - timedelta(days=7)):
            r["prev_value"] = float("nan")
        if not r["reliable"]:
            r["value"] = r["prev_value"] = float("nan")
    wf = factor.week_abc(w)
    channels = factor.week_channels(w)
    log.info("Факторы недели: %s", ", ".join(f"{name}={value:,.0f}" for name, value in wf.steps))

    ctx = external.context(conn, settings, day, live=live) if use_external else external.ExternalContext(
        enabled=False, errors=["внешние данные не запрашивались (--no-external)"])

    evaluations = anomalies.evaluate_all(w)
    log.info("Правила: %s", ", ".join(f"{e.rule.name}={e.status}" for e in evaluations))
    alerts = anomalies.data_alerts(w, results) + anomalies.business_alerts(w, evaluations, ctx)

    summary_text = report.summary(w, rows, results, wf, week_ok, ctx, alerts)

    chart = None
    drawn = {}
    if alert_charts:
        if week_ok:
            chart = charts.save_waterfall(wf, chart_dir / f"{report_date}-waterfall.png")
        # График к бизнес-тревоге, которую ещё предстоит отправить: показатель на фоне обычного
        # диапазона за 5 недель. Для уже стоящих в очереди инцидентов сообщение не уйдёт — и график не нужен.
        rules = {r.name: r for r in settings.rules}
        for a in alerts:
            if a.kind == "business" and a.name in rules and a.key not in (sent_keys or set()):
                rule = rules[a.name]
                drawn[a.key] = charts.save_alert(anomalies.history(w, rule, day), rule.title, rule.metric, a.start,
                                                 chart_dir / f"{report_date}-{rule.name}.png")
    md = report.markdown(w, summary_text, alerts, results, rows, evaluations, wf, channels)
    return DayResult(w, results, rows, evaluations, alerts, week_ok, wf, channels, ctx, summary_text, md, chart,
                     drawn)


def outbox_keys(conn: sqlite3.Connection) -> set[str]:
    return {r["key"] for r in conn.execute("select key from outbox")}


def save(conn: sqlite3.Connection, result: DayResult, mode: str, *, enqueue: bool, telegram_on: bool,
         mark_replay: bool, crash: bool = False) -> None:
    """Записать результаты дня одной транзакцией."""
    d = result.report_date.isoformat()
    w = result.window
    with store.transaction(conn):
        for table in ("report_metrics", "report_checks", "report_factors", "report_anomalies", "report_external"):
            conn.execute(f"delete from {table} where report_date = ?", (d,))
        conn.execute(
            "insert into reports (report_date, day, mode, reliable, text, created_at, markdown, stale) "
            "values (?, ?, ?, ?, ?, ?, ?, 0) "
            "on conflict (report_date) do update set day = excluded.day, mode = excluded.mode, "
            "reliable = excluded.reliable, text = excluded.text, created_at = excluded.created_at, "
            "markdown = excluded.markdown, stale = 0",
            (d, w.day.isoformat(), mode, int(w.reliable(w.day)), plain(result.summary), store.now(),
             result.markdown),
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
        if not result.week_ok:
            factor_rows = []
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
            + ([(d, "error", None, None, "; ".join(result.ctx.errors))] if result.ctx.errors else []),
        )
        if enqueue:
            status = "pending" if telegram_on else "local"
            messages = [(f"summary:{d}", "summary", mobile.page(result) if telegram_on else result.summary, str(result.chart) if result.chart else None)]
            messages += [(a.key, a.kind, mobile.alert_text(result, a) if telegram_on else a.text, str(result.alert_charts[a.key]) if a.key in result.alert_charts else None)
                         for a in result.alerts]
            conn.executemany(
                "insert into outbox (key, report_date, kind, text, photo, status, created_at) values (?, ?, ?, ?, ?, ?, ?) "
                "on conflict (key) do update set status='pending', text=excluded.text, photo=excluded.photo, "
                "report_date=excluded.report_date, created_at=excluded.created_at "
                "where outbox.status='local' and excluded.status='pending'",  # уже было — не дублируем
                [(key, d, kind, text, photo, status, store.now()) for key, kind, text, photo in messages],
            )
        if crash:
            raise RuntimeError("учебный сбой: результаты дня записаны в транзакцию, но она не зафиксирована")
        if mark_replay:
            store.advance_replay(conn, result.report_date)
    log.info("Результаты за %s записаны (%s)%s", d, mode, ", отметка replay обновлена" if mark_replay else "")


def _f(v) -> float | None:
    try:
        return None if v is None or pd.isna(v) else float(v)
    except TypeError:
        return None


def send_one(settings: Settings, kind: str, text: str, photo: str | Path | None,
             chat: str | None = None) -> None:
    """Одно сообщение из outbox.

    * Тревога с графиком — одной картинкой, текст тревоги в подписи (лимит подписи 1024 символа).
      Если Telegram отверг картинку (код 400), тревога уходит обычным текстом.
    * Сводка — текстом, под ней каскадная диаграмма. Диаграмма вторична: если она не ушла,
      текст уже доставлен, повторно его не шлём.
    """
    token, chat = settings.telegram_token, chat or settings.telegram_chat_id  # chat — ответ боту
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


def undelivered(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Сообщения, которые не доставлены: ждут, требуют сверки с чатом или отклонены."""
    marks = ",".join("?" * len(UNDELIVERED))
    return conn.execute(f"select key, status, attempts, error from outbox where status in ({marks}) "
                        "order by report_date, key", UNDELIVERED).fetchall()


def deliver(conn: sqlite3.Connection, settings: Settings) -> tuple[int, int]:
    """Отправить сообщения из outbox. Вернуть (отправлено, не доставлено всего).

    * Успех — status sent.
    * DeliveryUnknown (потерян ответ, 5xx) — status unknown, автоматически не повторяем, рассылку
      останавливаем: связь, скорее всего, не работает и для остальных.
    * 400 — отказ именно этому сообщению (длина, разметка, подпись): status failed, идём дальше.
    * Прочий отказ (401, 403, 429 после повторов, нет соединения) — attempts + 1 и остановка.
      После MAX_ATTEMPTS попыток сообщение получает failed: одна запись не держит очередь вечно.
    Записи failed и unknown видны в prime status; повтор разрешает prime resolve <ключ> retry.
    """
    pending = conn.execute(
        "select * from outbox where status = 'pending' "
        "order by report_date, case kind when 'summary' then 0 when 'data' then 1 else 2 end, created_at"
    ).fetchall()

    def remaining():
        return len(undelivered(conn))

    if not pending:
        return 0, remaining()
    if not settings.telegram_enabled:
        log.warning("Telegram не настроен (TELEGRAM_TOKEN / TELEGRAM_CHAT_ID): %d сообщений ждут", len(pending))
        return 0, remaining()
    sent = 0
    for row in pending:
        # Один получатель даже при одновременных report и replay. После аварии
        # запись sending требует ручной сверки, как и потеря ответа Telegram.
        claim = conn.execute("update outbox set status='sending' where key=? and status='pending'",
                             (row["key"],))
        if not claim.rowcount:
            continue
        try:
            send_one(settings, row["kind"], row["text"], row["photo"])
        except telegram.DeliveryUnknown as error:
            _mark(conn, row, "unknown", error)
            return sent, remaining()
        except telegram.TelegramError as error:
            attempts = row["attempts"] + 1
            if error.status == 400:
                _mark(conn, row, "failed", error, attempts)
                continue
            _mark(conn, row, "failed" if attempts >= MAX_ATTEMPTS else "pending", error, attempts)
            return sent, remaining()
        with store.transaction(conn):
            conn.execute("update outbox set status = 'sent', sent_at = ?, error = null where key = ?",
                         (store.now(), row["key"]))
        sent += 1
        log.info("Отправлено в Telegram: %s", row["key"])
    return sent, remaining()


def _mark(conn: sqlite3.Connection, row, status: str, error: Exception, attempts: int | None = None) -> None:
    attempts = row["attempts"] if attempts is None else attempts
    conn.execute("update outbox set error=?, status=?, attempts=? where key=?",
                 (str(error), status, attempts, row["key"]))
    log.warning("Telegram %s: %s; статус %s, попыток %d", row["key"], error, status, attempts)


def _write_atomic(path: Path, text: str) -> Path:
    """Записать файл целиком или не трогать вовсе: временный файл рядом и os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def write_local(settings: Settings, result: DayResult) -> Path:
    """Полный отчёт в Markdown — запасной канал без сети."""
    return _write_atomic(settings.reports_dir / f"{result.report_date}.md", result.markdown)


def export_missing(conn: sqlite3.Connection, settings: Settings) -> list[Path]:
    """Восстановить файлы reports/<дата>.md, которых нет на диске, из текста в SQLite.

    Так сбой записи файла после фиксации дня не теряет отчёт: следующий запуск его допишет.
    """
    written = []
    for row in conn.execute("select report_date, markdown from reports where markdown is not null "
                            "order by report_date"):
        path = settings.reports_dir / f"{row['report_date']}.md"
        if not path.exists():
            written.append(_write_atomic(path, row["markdown"]))
            log.info("Восстановлен файл отчёта %s", path.name)
    return written

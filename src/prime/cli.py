"""Командная строка: uv run prime <команда>.

    prime report --date 2026-08-24       полный отчёт за дату (и отправка в Telegram)
    prime market --date 2026-12-11       проверка двух API за дату рынка без отправки
    prime replay                         следующий необработанный день учебной истории
    prime backfill --start … --end …     пересчёт периода без отправки
    prime status                         где replay, последние запуски, очередь сообщений
    prime preview --date 2026-08-23      прислать отчёт в Telegram «на посмотреть», ничего не записывая
    prime verify --date 2026-03-02 …     сверить числа отчёта с сырыми данными базы
    prime backup                         копия локального хранилища в backups/
    prime reset-replay                   вернуть replay к первой дате (с резервной копией)
    prime telegram                       проверить бота и узнать chat_id
    prime dashboard                      открыть дашборд Streamlit

Коды выхода report, replay и backfill: 0 — всё сделано; 1 — ошибка, день не сохранён;
2 — дата вне истории или неверные параметры; 3 — день сохранён (replay продвинулся),
но файл отчёта не записан или сообщения не доставлены: см. журнал и prime status.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from prime import pipeline, store, telegram
from prime.config import Settings, load_settings, secrets
from prime.log import setup_logging
from prime.markup import plain
from prime.source import Loader, calendar

log = logging.getLogger("prime")

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_PARTIAL = 0, 1, 2, 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prime", description="Мониторинг подписки ПРАЙМ")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный журнал и на экран")
    commands = parser.add_subparsers(dest="command", required=True)

    def delivery(p: argparse.ArgumentParser) -> None:
        p.add_argument("--no-send", action="store_true", help="не отправлять в Telegram")
        p.add_argument("--print", dest="print_", action="store_true", help="напечатать отчёт в консоль")
        sources = p.add_mutually_exclusive_group()
        sources.add_argument("--no-external", action="store_true", help="не запрашивать ЦБ и МосБиржу")
        sources.add_argument("--live", action="store_true", help="заново запросить обе даты у внешних API")

    p = commands.add_parser("report", help="отчёт за одну дату")
    p.add_argument("--date", type=date.fromisoformat, required=True, help="дата отчёта, ГГГГ-ММ-ДД")
    delivery(p)
    p.add_argument("--refresh", action="store_true", help="заново запросить факты, каналы и тарифы окна отчёта")

    p = commands.add_parser("replay", help="обработать следующий день учебной истории")
    delivery(p)
    p.add_argument("--crash", action="store_true", help="учебный сбой посреди записи дня")

    p = commands.add_parser("backfill", help="пересчитать период без отправки в Telegram")
    p.add_argument("--start", type=date.fromisoformat, required=True)
    p.add_argument("--end", type=date.fromisoformat, required=True)
    p.add_argument("--no-external", action="store_true", help="не запрашивать ЦБ и МосБиржу")

    p = commands.add_parser("market", help="запросить рынок за завершённый день UTC, без подписок и Telegram")
    p.add_argument("--date", type=date.fromisoformat, help="дата рынка, по умолчанию вчера по UTC")
    p = commands.add_parser("moex-import", help="загрузить архив закрытий индекса из CSV без сети")
    p.add_argument("path", type=Path)
    p = commands.add_parser("resolve", help="после проверки чата отметить доставку или разрешить повтор")
    p.add_argument("key")
    p.add_argument("decision", choices=["sent", "retry", "drop"],
                   help="sent — уже есть в чате; retry — отправить снова; drop — не отправлять")
    commands.add_parser("status", help="состояние replay, последние запуски, очередь сообщений")
    p = commands.add_parser("preview", help="прислать отчёт за дату в Telegram с пометкой «предпросмотр», "
                                            "ничего не записывая")
    p.add_argument("--date", type=date.fromisoformat, required=True, help="дата отчёта, ГГГГ-ММ-ДД")
    p.add_argument("--no-external", action="store_true", help="не запрашивать ЦБ и МосБиржу")

    p = commands.add_parser("verify", help="сверить числа отчёта с сырыми данными учебной базы")
    p.add_argument("--date", type=date.fromisoformat, nargs="+", required=True, help="даты отчёта, ГГГГ-ММ-ДД")

    commands.add_parser("backup", help="резервная копия локального хранилища в backups/")
    commands.add_parser("reset-replay", help="начать replay заново с первой даты (перед этим — резервная копия)")
    commands.add_parser("telegram", help="проверить бота и показать chat_id")
    commands.add_parser("bot", help="отвечать на /report ДАТА и /period С ПО в личном чате")
    commands.add_parser("dashboard", help="запустить дашборд Streamlit")
    return parser


def _print(result: pipeline.DayResult) -> None:
    """Сводка и тревоги, начавшиеся в анализируемый день (продолжающиеся — строкой в сводке)."""
    print(plain(result.summary))
    for alert in result.alerts:
        if alert.is_new:
            print("\n" + plain(alert.text))


def _run_day(conn, settings: Settings, loader: Loader, report_date: date, mode: str,
             args) -> tuple[pipeline.DayResult, list[str]]:
    """Один день: расчёт → фиксация → файл → доставка. Вернуть результат и список проблем выходов."""
    send = not getattr(args, "no_send", True) and mode != "backfill"
    if getattr(args, "run_id", None) and mode == "replay":
        store.run_set_date(conn, args.run_id, report_date)
    queued = pipeline.outbox_keys(conn)
    if send and settings.telegram_enabled:
        queued -= {r["key"] for r in conn.execute("select key from outbox where status='local'")}
    result = pipeline.compute(conn, settings, loader, report_date, use_external=not args.no_external,
                              sent_keys=queued, alert_charts=mode != "backfill", live=getattr(args, "live", False))
    pipeline.save(conn, result, mode, enqueue=send, telegram_on=settings.telegram_enabled,
                  mark_replay=mode == "replay", crash=getattr(args, "crash", False))
    # День зафиксирован. Дальше — вторичные выходы: их сбой день не откатывает.
    problems = []
    try:
        path = pipeline.write_local(settings, result)
        log.info("Отчёт сохранён: %s", path.relative_to(settings.root) if path.is_relative_to(settings.root) else path)
    except OSError as error:
        log.error("Отчёт за %s сохранён в SQLite, но файл не записан (%s); "
                  "следующий запуск восстановит его", report_date, type(error).__name__)
        problems.append(f"файл отчёта не записан: {type(error).__name__}")
    if send:
        sent, left = pipeline.deliver(conn, settings)
        log.info("Telegram: отправлено %d, не доставлено %d", sent, left)
        problems += _delivery_problems(conn)
    new = [a.key for a in result.alerts if a.key not in queued]
    log.info("Тревоги: впервые в очереди %d %s, всего по дню %d", len(new), new, len(result.alerts))
    if getattr(args, "print_", False) or (send and not settings.telegram_enabled):
        _print(result)
    return result, problems


def _delivery_problems(conn) -> list[str]:
    rows = pipeline.undelivered(conn)
    if not rows:
        return []
    log.error("Не доставлено сообщений: %d (%s). Проверьте prime status",
              len(rows), ", ".join(f"{r['key']}={r['status']}" for r in rows[:10]))
    return [f"не доставлено сообщений: {len(rows)}"]


def _restore_files(conn, settings: Settings) -> list[str]:
    try:
        pipeline.export_missing(conn, settings)
    except OSError as error:
        log.error("Не удалось восстановить файлы отчётов (%s)", type(error).__name__)
        return [f"файлы отчётов не восстановлены: {type(error).__name__}"]
    return []


def _code(problems: list[str]) -> int:
    for problem in problems:
        print(f"Внимание: {problem}", file=sys.stderr)
    return EXIT_PARTIAL if problems else EXIT_OK


def cmd_report(conn, settings, loader, args) -> int:
    problems = _restore_files(conn, settings)
    if args.refresh:
        pipeline.check_date(settings, args.date)
        changed, tariffs_changed = loader.refresh_window(*pipeline.window_bounds(settings, args.date))
        _mark_stale(conn, settings, args.date, changed, tariffs_changed)
    _, day_problems = _run_day(conn, settings, loader, args.date, "report", args)
    return _code(problems + day_problems)


def _mark_stale(conn, settings: Settings, current: date, changed: list[date], tariffs_changed: bool) -> None:
    """Отметить сохранённые отчёты, чьё окно задели исправленные данные. Их нужно пересчитать."""
    stale = []
    for row in conn.execute("select report_date from reports where report_date != ?", (current.isoformat(),)):
        report_date = date.fromisoformat(row["report_date"])
        first, last = pipeline.window_bounds(settings, report_date)
        if tariffs_changed or any(first <= d <= last for d in changed):
            stale.append(report_date)
    with store.transaction(conn):
        conn.executemany("update reports set stale = 1 where report_date = ?", [(d.isoformat(),) for d in stale])
    if stale:
        log.warning("После refresh устарели отчёты: %s", ", ".join(map(str, stale)))
        print(f"Исправленные данные затрагивают {len(stale)} сохранённых отчётов ({stale[0]} … {stale[-1]}). "
              f"Пересчитайте их: prime backfill --start {stale[0]} --end {stale[-1]}")


def cmd_replay(conn, settings, loader, args) -> int:
    problems = _restore_files(conn, settings)
    done = store.last_done(conn)
    report_date = done + timedelta(days=1) if done else settings.replay_start
    if done is None:
        pipeline.check_date(settings, report_date)
    if report_date > settings.last_report_date:
        if not args.no_send and settings.telegram_enabled:
            pipeline.deliver(conn, settings)
            problems += _delivery_problems(conn)
        log.info("replay: учебная история закончилась (последний отчёт %s), обрабатывать нечего", done)
        print(f"Обрабатывать нечего: последняя дата отчёта {done} уже обработана.")
        return _code(problems)
    log.info("replay: последний обработанный %s, берём %s", done, report_date)
    _, day_problems = _run_day(conn, settings, loader, report_date, "replay", args)
    print(f"Обработана дата отчёта {report_date:%d.%m.%Y}")
    return _code(problems + day_problems)


def cmd_backfill(conn, settings, loader, args) -> int:
    if args.end < args.start:
        raise pipeline.OutOfHistory("--end раньше --start")
    pipeline.check_date(settings, args.start)
    pipeline.check_date(settings, args.end)
    first, _ = pipeline.window_bounds(settings, args.start)
    loader.ensure_facts(first, args.end - timedelta(days=1))  # одной пачкой на весь период
    counts = {"business": 0, "data": 0}
    seen: set[str] = set()
    problems = _restore_files(conn, settings)
    for report_date in calendar(args.start, args.end):
        result, day_problems = _run_day(conn, settings, loader, report_date, "backfill", args)
        problems += day_problems
        for a in result.alerts:
            if a.key not in seen:
                seen.add(a.key)
                counts[a.kind] += 1
    print(f"Пересчитано дат: {(args.end - args.start).days + 1}; инцидентов: "
          f"бизнес {counts['business']}, качество данных {counts['data']}")
    for key in sorted(seen):
        print("  ", key)
    return _code(problems)


def cmd_market(conn, settings, loader, args) -> int:
    from prime import external

    today = datetime.now(timezone.utc).date()
    day = args.date or today - timedelta(days=1)
    if day >= today or day < date.min + timedelta(days=21):
        print("Укажите завершённый день по UTC. Будущих закрытий нет.", file=sys.stderr)
        return 2
    print(f"Рынок на {day} и {day - timedelta(days=7)}. Даты ниже — фактические даты источников.")
    ctx = external.context(conn, settings, day, live=True)
    for item in ctx.items:
        value = item.value if item.value is not None else "—"
        prev = item.prev_value if item.prev_value is not None else "—"
        print(f"{item.item}: {value} / {prev} · {item.note}")
    for error in ctx.errors:
        print(f"Внимание: {error}")
    if any(item.item == "IMOEX" and item.value is not None for item in ctx.items):
        print("Источник IMOEX — ПАО Московская Биржа https://www.moex.com/ru/indices")
    return 0 if ctx.ok else 1


def cmd_moex_import(conn, settings, loader, args) -> int:
    from prime.external import import_moex, weekday_gaps
    count = import_moex(conn, settings, args.path)
    print(f"{settings.moex_index}: загружено торговых дней — {count}")
    gaps = weekday_gaps(conn, settings.moex_index, settings.first_day - timedelta(days=7),
                        settings.last_report_date - timedelta(days=1))
    if gaps:
        # Архив не отличает праздник от пропуска: такие дни подтвердит API при первом отчёте с сетью.
        print(f"Будних дней без закрытия: {len(gaps)} (первый {gaps[0]}). Пока API их не подтвердит, "
              "отчёты на эти даты пометят индекс как неполный.")
    return 0


def cmd_resolve(conn, settings, loader, args):
    """Ручное решение по сообщению с неопределённой доставкой (unknown, sending) или отклонённому (failed)."""
    status = {"sent": "sent", "retry": "pending", "drop": "dropped"}[args.decision]
    changed = conn.execute(
        "update outbox set status=?, sent_at=?, error=null, attempts=0 "
        "where key=? and status in ('unknown','sending','failed')",
        (status, store.now() if status == "sent" else None, args.key))
    if not changed.rowcount:
        print("Нет такого сообщения с неопределённым статусом или отказом.", file=sys.stderr)
        return 2
    print({"sent": "Доставка подтверждена.", "pending": "Повтор разрешён при следующей рассылке.",
           "dropped": "Сообщение больше не будет отправляться."}[status])
    return 0


def cmd_status(conn, settings, loader, args) -> int:
    print(f"replay: последний обработанный {store.last_done(conn)}, старт {settings.replay_start}, "
          f"конец {settings.last_report_date}")
    next_date = store.last_done(conn)
    next_date = next_date + timedelta(days=1) if next_date else settings.replay_start
    print(f"Осталось запусков replay: {max(0, (settings.last_report_date - next_date).days + 1)}")
    if next_date <= settings.last_report_date:
        print(f"Следующий отчёт: {next_date}, данные за {next_date - timedelta(days=1)}")
    print(f"Telegram: {'настроен' if settings.telegram_enabled else 'не настроен'}")
    print("Очередь:", dict(conn.execute("select status, count(*) from outbox group by status").fetchall()))
    for row in conn.execute("select key, status from outbox where status in ('unknown','sending')"):
        print("Проверить в чате:", row["key"], row["status"])
    for row in conn.execute("select key, attempts, error from outbox where status = 'failed'"):
        print("Отклонено Telegram:", row["key"], f"попыток {row['attempts']}:", row["error"])
    stale = [r[0] for r in conn.execute("select report_date from reports where stale = 1 order by report_date")]
    if stale:
        print(f"Устаревшие после refresh отчёты: {len(stale)} ({stale[0]} … {stale[-1]})")
    print("Последние обработки replay:")
    for row in conn.execute("select started_at,report_date,status,source from runs where command='replay' "
                            "order by run_id desc limit 10"):
        print(" ", row["started_at"], row["report_date"] or "—", row["status"], row["source"] or "—")
    print("Последние запуски:")
    for r in conn.execute("select * from runs order by run_id desc limit 10"):
        print(f"  {r['started_at']}  {r['command']:<9} {r['report_date'] or '':<10}  {r['status']:<7} "
              f"{r['source'] or '—':<9} {r['error'] or ''}")
    return 0


def cmd_preview(conn, settings, loader, args) -> int:
    """Предпросмотр оформления: считаем день как обычно, но не пишем результаты и не трогаем outbox.

    Поэтому preview можно запускать сколько угодно раз: защита от повторных сообщений
    (ключи в outbox) для настоящих report и replay остаётся нетронутой.
    """
    # Картинки — во временную папку: сохранённые reports/*.png, на которые ссылается outbox, не трогаем.
    with tempfile.TemporaryDirectory(prefix="prime-preview-") as folder:
        result = pipeline.compute(conn, settings, loader, args.date, use_external=not args.no_external,
                                  sent_keys=set(), chart_dir=Path(folder))
        if not settings.telegram_enabled:
            _print(result)
            return 0
        mark = "🧪 <i>предпросмотр, не настоящая рассылка</i>\n"
        pipeline.send_one(settings, "summary", mark + result.summary, result.chart)
        for alert in result.alerts:
            pipeline.send_one(settings, alert.kind, mark + alert.text, result.alert_charts.get(alert.key))
    print(f"Предпросмотр за {args.date} отправлен: сводка и тревог {len(result.alerts)}")
    return 0


def cmd_verify(conn, settings, loader, args) -> int:
    from prime import verify
    from prime.config import get_engine

    for report_date in args.date:
        pipeline.check_date(settings, report_date)
    engine = get_engine(settings)
    bad = 0
    for report_date in args.date:
        first, _ = pipeline.window_bounds(settings, report_date)
        loader.ensure_facts(first, report_date - timedelta(days=1))
        lines = verify.verify_day(engine, conn, settings, report_date)
        bad += sum(not x.ok for x in lines)
        print(verify.render(report_date, lines) + "\n")
    engine.dispose()
    return 1 if bad else 0


def cmd_backup(conn, settings, loader, args) -> int:
    path = store.backup(conn, settings.root / "backups")
    print(f"Резервная копия: {path.relative_to(settings.root)}")
    return 0


def cmd_reset_replay(conn, settings, loader, args) -> int:
    path = store.backup(conn, settings.root / "backups")
    removed = store.reset_replay(conn, settings.replay_start, settings.last_report_date)
    log.info("reset-replay: копия %s, удалено из outbox %d", path.name, removed)
    print(f"Резервная копия: {path.relative_to(settings.root)}")
    print(f"replay начнёт заново с {settings.replay_start}; из очереди Telegram убрано сообщений: {removed}. "
          f"Откатить: остановите дашборд и replay и скопируйте копию на место {settings.db_path.name}.")
    return 0


def cmd_telegram(conn, settings, loader, args) -> int:
    if not settings.telegram_token:
        print("В .env нет TELEGRAM_TOKEN. Создайте бота у @BotFather командой /newbot.")
        return 1
    chats = telegram.chat_ids(settings.telegram_token)
    if not chats:
        print("Боту ещё никто не писал. Напишите ему любое сообщение и повторите команду.")
    for chat_id, title in chats:
        print(f"chat_id {chat_id}  {title}")
    if settings.telegram_chat_id:
        telegram.send_message(settings.telegram_token, settings.telegram_chat_id, "ПРАЙМ-мониторинг: проверка связи ✅")
        print(f"Тестовое сообщение отправлено в {settings.telegram_chat_id}")
    return 0


def cmd_dashboard(conn, settings, loader, args) -> int:
    app = settings.root / "dashboard" / "app.py"
    return subprocess.call([sys.executable, "-m", "streamlit", "run", str(app), "--server.address=127.0.0.1"])


def cmd_bot(conn, settings, loader, args) -> int:
    from prime.bot import listen
    listen(conn, settings, loader)
    return 0


COMMANDS = {
    "bot": cmd_bot, "resolve": cmd_resolve,
    "market": cmd_market, "moex-import": cmd_moex_import,
    "report": cmd_report, "replay": cmd_replay, "backfill": cmd_backfill,
    "status": cmd_status, "telegram": cmd_telegram, "dashboard": cmd_dashboard,
    "preview": cmd_preview, "verify": cmd_verify, "backup": cmd_backup, "reset-replay": cmd_reset_replay,
}


def main() -> None:
    args = _parser().parse_args()
    settings = load_settings()
    setup_logging(settings.log_file, secrets(settings), verbose=args.verbose)
    log.info("Запуск: prime %s", args.command)
    log.info("Настройки: %s", settings)

    conn = store.connect(settings.db_path)
    loader = Loader(conn, settings)
    report_date = getattr(args, "date", None) or getattr(args, "start", None)
    tracked = args.command in ("report", "replay", "backfill")
    run_id = store.run_started(conn, args.command, report_date) if tracked else None
    args.run_id = run_id
    try:
        code = COMMANDS[args.command](conn, settings, loader, args)
    except pipeline.OutOfHistory as error:
        log.warning("%s", error)
        print(error, file=sys.stderr)
        code = EXIT_USAGE
        if run_id:
            store.run_finished(conn, run_id, "skipped", str(error))
    except Exception as error:
        log.exception("Запуск упал")
        if run_id:
            store.run_finished(conn, run_id, "error", f"{type(error).__name__}")
        _notify_failure(settings, args, error, conn)
        sys.exit(EXIT_ERROR)
    else:
        if run_id:
            partial = code == EXIT_PARTIAL
            store.run_finished(conn, run_id, "partial" if partial else "ok",
                               "файл или доставка не завершены" if partial else None)
        log.info("Готово, код %d", code)
    finally:
        loader.close()
        conn.close()
    sys.exit(code)


def _failed_date(conn, args) -> date | None:
    """Дата отчёта упавшего запуска: из --date или из журнала запусков (replay пишет её до расчёта)."""
    if getattr(args, "date", None):
        return args.date
    try:
        row = conn.execute("select report_date from runs where run_id = ?", (getattr(args, "run_id", None),)).fetchone()
    except Exception:  # noqa: BLE001 — хранилище могло упасть вместе с запуском
        return None
    return date.fromisoformat(row["report_date"]) if row and row["report_date"] else None


def _notify_failure(settings: Settings, args, error: Exception, conn=None) -> None:
    """О неудачном запуске по расписанию узнаём сами: «запуск за дату упал: тип ошибки», без деталей и секретов."""
    if args.command not in ("replay", "report") or getattr(args, "no_send", False) or not settings.telegram_enabled:
        return
    failed = _failed_date(conn, args) if conn is not None else getattr(args, "date", None)
    when = f"за {failed:%d.%m.%Y}" if failed else "(дата не определена)"
    try:
        telegram.send_message(settings.telegram_token, settings.telegram_chat_id,
                              f"❌ prime {args.command} {when} упал: {type(error).__name__}. "
                              "Подробности в logs/prime.log")
    except Exception:  # noqa: BLE001 — уведомление о сбое не должно маскировать сам сбой
        log.warning("Не удалось отправить уведомление о сбое")

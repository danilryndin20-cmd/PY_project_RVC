"""Командная строка: uv run prime <команда>.

    prime report --date 2026-08-24       полный отчёт за дату (и отправка в Telegram)
    prime replay                         следующий необработанный день учебной истории
    prime backfill --start … --end …     пересчёт периода без отправки
    prime status                         где replay, последние запуски, очередь сообщений
    prime preview --date 2026-08-23      прислать отчёт в Telegram «на посмотреть», ничего не записывая
    prime verify --date 2026-03-02 …     сверить числа отчёта с сырыми данными базы
    prime backup                         копия локального хранилища в backups/
    prime reset-replay                   вернуть replay к первой дате (с резервной копией)
    prime telegram                       проверить бота и узнать chat_id
    prime dashboard                      открыть дашборд Streamlit
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from datetime import date, timedelta

from prime import pipeline, store, telegram
from prime.config import Settings, load_settings, secrets
from prime.log import setup_logging
from prime.markup import plain
from prime.source import Loader, calendar

log = logging.getLogger("prime")


def _parser() -> argparse.ArgumentParser: 
    parser = argparse.ArgumentParser(prog="prime", description="Мониторинг подписки ПРАЙМ") #Мы создаём объект, который умеет разбирать аргументы командной строки
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный журнал и на экран")
    commands = parser.add_subparsers(dest="command", required=True)

    def delivery(p: argparse.ArgumentParser) -> None: #Функция delivery() выделена в отдельный блок, чтобы не дублировать одинаковые аргументы для разных команд CLI.
        p.add_argument("--no-send", action="store_true", help="не отправлять в Telegram")
        p.add_argument("--print", dest="print_", action="store_true", help="напечатать отчёт в консоль")
        p.add_argument("--no-external", action="store_true", help="не запрашивать ЦБ и МосБиржу")

    p = commands.add_parser("report", help="отчёт за одну дату")
    p.add_argument("--date", type=date.fromisoformat, required=True, help="дата отчёта, ГГГГ-ММ-ДД")
    delivery(p)

    p = commands.add_parser("replay", help="обработать следующий день учебной истории")
    delivery(p)
    p.add_argument("--crash", action="store_true", help="учебный сбой посреди записи дня")

    p = commands.add_parser("backfill", help="пересчитать период без отправки в Telegram")
    p.add_argument("--start", type=date.fromisoformat, required=True)
    p.add_argument("--end", type=date.fromisoformat, required=True)
    p.add_argument("--no-external", action="store_true", help="не запрашивать ЦБ и МосБиржу")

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
    commands.add_parser("dashboard", help="запустить дашборд Streamlit")
    return parser


def _print(result: pipeline.DayResult, sent_keys: set[str]) -> None:
    """Как в Telegram: сводка и только новые тревоги (по открытым инцидентам — строка в сводке)."""
    print(plain(result.summary))
    for alert in result.alerts:
        if alert.key not in sent_keys:
            print("\n" + plain(alert.text))


def _run_day(conn, settings: Settings, loader: Loader, report_date: date, mode: str, args) -> pipeline.DayResult:
    send = not getattr(args, "no_send", True) and mode != "backfill"
    if getattr(args, "run_id", None) and mode == "replay":
        store.run_set_date(conn, args.run_id, report_date)
    sent_keys = pipeline.outbox_keys(conn) #Получаем ключи сообщений
    result = pipeline.compute(conn, settings, loader, report_date, use_external=not args.no_external, #Выполняем расчётыs
                              sent_keys=sent_keys, alert_charts=mode != "backfill")
    pipeline.save(conn, result, mode, enqueue=send, telegram_on=settings.telegram_enabled,
                  mark_replay=mode == "replay", crash=getattr(args, "crash", False))
    path = pipeline.write_local(settings, result)
    log.info("Отчёт сохранён: %s", path.relative_to(settings.root))
    if send:
        sent, left = pipeline.deliver(conn, settings)
        log.info("Telegram: отправлено %d, ждут отправки %d", sent, left)
    new = [a.key for a in result.alerts if a.key not in sent_keys]
    log.info("Тревоги: новых %d %s, продолжающихся %d", len(new), new, len(result.alerts) - len(new))
    if getattr(args, "print_", False) or (send and not settings.telegram_enabled):
        _print(result, sent_keys)
    return result


def cmd_report(conn, settings, loader, args) -> int:
    _run_day(conn, settings, loader, args.date, "report", args)
    return 0


def cmd_replay(conn, settings, loader, args) -> int:
    done = store.last_done(conn)
    report_date = done + timedelta(days=1) if done else settings.replay_start #Если ни одной даты ещё не обработано, используется replay_start из настроек
    if report_date > settings.last_report_date:
        log.info("replay: учебная история закончилась (последний отчёт %s), обрабатывать нечего", done)
        print(f"Обрабатывать нечего: последняя дата отчёта {done} уже обработана.")
        return 0
    log.info("replay: последний обработанный %s, берём %s", done, report_date)
    _run_day(conn, settings, loader, report_date, "replay", args)
    print(f"Обработана дата отчёта {report_date:%d.%m.%Y}")
    return 0


def cmd_backfill(conn, settings, loader, args) -> int:
    if args.end < args.start:
        raise SystemExit("--end раньше --start")
    first, _ = pipeline.window_bounds(settings, args.start)
    loader.ensure_facts(first, args.end - timedelta(days=1))  # одной пачкой на весь период
    counts = {"business": 0, "data": 0}
    seen: set[str] = set()
    for report_date in calendar(args.start, args.end):
        result = _run_day(conn, settings, loader, report_date, "backfill", args)
        for a in result.alerts:
            if a.key not in seen:
                seen.add(a.key)
                counts[a.kind] += 1
    print(f"Пересчитано дат: {(args.end - args.start).days + 1}; инцидентов: "
          f"бизнес {counts['business']}, качество данных {counts['data']}")
    for key in sorted(seen):
        print("  ", key)
    return 0


def cmd_status(conn, settings, loader, args) -> int: #Показывает состояние и историю запусков
    print(f"replay: последний обработанный {store.last_done(conn)}, старт {settings.replay_start}, "
          f"конец {settings.last_report_date}")
    print(f"Telegram: {'настроен' if settings.telegram_enabled else 'не настроен'}")
    print("Очередь:", dict(conn.execute("select status, count(*) from outbox group by status").fetchall()))
    print("Последние запуски:")
    for r in conn.execute("select * from runs order by run_id desc limit 10"):
        print(f"  {r['started_at']}  {r['command']:<9} {r['report_date'] or '':<10}  {r['status']:<7} {r['error'] or ''}")
    return 0


def cmd_preview(conn, settings, loader, args) -> int:
    """Предпросмотр оформления: считаем день как обычно, но не пишем результаты и не трогаем outbox.

    Поэтому preview можно запускать сколько угодно раз: защита от повторных сообщений
    (ключи в outbox) для настоящих report и replay остаётся нетронутой.
    """
    result = pipeline.compute(conn, settings, loader, args.date, use_external=not args.no_external, sent_keys=set())
    if not settings.telegram_enabled:
        _print(result, set())
        return 0
    mark = "🧪 <i>предпросмотр, не настоящая рассылка</i>\n"
    pipeline.send_one(settings, "summary", mark + result.summary, result.chart)
    for alert in result.alerts:
        pipeline.send_one(settings, alert.kind, mark + alert.text, result.alert_charts.get(alert.key))
    print(f"Предпросмотр за {args.date} отправлен: сводка и тревог {len(result.alerts)}")
    return 0


def cmd_verify(conn, settings, loader, args) -> int: #Сверяет расчёты с исходной базой
    from prime import verify
    from prime.config import get_engine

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


def cmd_reset_replay(conn, settings, loader, args) -> int: #Сбрасывает состояние replay после резервного копирования
    path = store.backup(conn, settings.root / "backups")
    removed = store.reset_replay(conn, settings.replay_start, settings.last_report_date)
    log.info("reset-replay: копия %s, удалено из outbox %d", path.name, removed)
    print(f"Резервная копия: {path.relative_to(settings.root)}")
    print(f"replay начнёт заново с {settings.replay_start}; из очереди Telegram убрано сообщений: {removed}. "
          f"Откатить: остановите дашборд и replay и скопируйте копию на место {settings.db_path.name}.")
    return 0


def cmd_telegram(conn, settings, loader, args) -> int: #Проверяет бота и chat_id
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
    return subprocess.call([sys.executable, "-m", "streamlit", "run", str(app)])


COMMANDS = {
    "report": cmd_report, "replay": cmd_replay, "backfill": cmd_backfill,
    "status": cmd_status, "telegram": cmd_telegram, "dashboard": cmd_dashboard,
    "preview": cmd_preview, "verify": cmd_verify, "backup": cmd_backup, "reset-replay": cmd_reset_replay,
}


def main() -> None: # pyproject.toml prime = "prime.cli:main"приводит к вызову функции main() из cli.py
    args = _parser().parse_args() # Определяем команду и параметры
    settings = load_settings() #Загружаем config.toml и .env
    setup_logging(settings.log_file, secrets(settings), verbose=args.verbose) # Настраиваем журналирование
    log.info("Запуск: prime %s", " ".join(sys.argv[1:]))
    log.info("Настройки: %s", settings)

    conn = store.connect(settings.db_path) #Подключаемся к SQLite
    loader = Loader(conn, settings)#Создаём объект загрузчика данных
    report_date = getattr(args, "date", None) or getattr(args, "start", None)

    tracked = args.command in ("report", "replay", "backfill")
    run_id = store.run_started(conn, args.command, report_date) if tracked else None # Затем определяется, нужно ли регистрировать запуск в таблице runs
    args.run_id = run_id
    try: #Выполнение выбранной команды
        code = COMMANDS[args.command](conn, settings, loader, args) # Если пользователь ввёл replay, то COMMANDS["replay"]
    except pipeline.OutOfHistory as error:
        log.warning("%s", error)
        print(error, file=sys.stderr)
        code = 2
        if run_id:
            store.run_finished(conn, run_id, "skipped", str(error))
    except Exception as error:
        log.exception("Запуск упал")
        if run_id:
            store.run_finished(conn, run_id, "error", f"{type(error).__name__}")
        _notify_failure(settings, args, error)
        sys.exit(1)
    else:
        if run_id:
            store.run_finished(conn, run_id, "ok")
        log.info("Готово")
    finally:
        loader.close()
    sys.exit(code)


def _notify_failure(settings: Settings, args, error: Exception) -> None:
    """О неудачном запуске по расписанию узнаём сами: короткое сообщение без деталей и секретов."""
    if args.command not in ("replay", "report") or getattr(args, "no_send", False) or not settings.telegram_enabled:
        return
    try:
        telegram.send_message(settings.telegram_token, settings.telegram_chat_id,
                              f"❌ prime {args.command} упал: {type(error).__name__}. Подробности в logs/prime.log")
    except Exception:  # noqa: BLE001 — уведомление о сбое не должно маскировать сам сбой
        log.warning("Не удалось отправить уведомление о сбое")

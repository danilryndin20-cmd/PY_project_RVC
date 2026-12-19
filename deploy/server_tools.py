"""Помощники для выкладки на сервер. Код приложения не меняют, только читают и проверяют.

Запуск из корня проекта:

    uv run python deploy/server_tools.py plan --first-run 2026-12-18
    uv run python deploy/server_tools.py units --user prime --dir /home/prime/prime-monitor --out /tmp/units
    uv run python deploy/server_tools.py runs --days 7
    uv run python deploy/server_tools.py rehearse
    uv run python deploy/server_tools.py secrets

plan      — какую дату поставить в PRIME_REPLAY_START, чтобы история не кончилась до защиты.
units     — юниты systemd из schedule/ с путями этого сервера.
runs      — журнал запусков: есть ли автоматические запуски за каждый из последних N дней.
rehearse  — проверочные даты задания в песочнице: отдельная копия хранилища и папки отчётов,
            без Telegram. Рабочее хранилище, очередь сообщений и позиция replay не меняются.
secrets   — значения из .env не попали в файлы под Git и в историю коммитов (значения не печатаются).

Код завершения: 0 — всё в порядке, 1 — есть замечание (FAIL), 2 — неверные параметры.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEDULE = ROOT / "schedule"
DEFENSE = date(2026, 12, 26)          # дата защиты из задания
RUN_LOG_DAYS = 7                      # журнал автоматических запусков за 7 дней

OK, WARN, FAIL = "OK", "WARN", "FAIL"


@dataclass
class Finding:
    level: str
    text: str


@dataclass
class Verdict:
    findings: list[Finding] = field(default_factory=list)

    def add(self, level: str, text: str) -> None:
        self.findings.append(Finding(level, text))

    @property
    def failed(self) -> bool:
        return any(f.level == FAIL for f in self.findings)

    def render(self) -> str:
        return "\n".join(f"[{f.level:4}] {f.text}" for f in self.findings)


def _config() -> dict:
    with open(os.environ.get("PRIME_CONFIG") or ROOT / "config.toml", "rb") as fh:
        return tomllib.load(fh)


# ---------------------------------------------------------------------------
# plan: стартовая дата replay
# ---------------------------------------------------------------------------

@dataclass
class Plan:
    replay_start: date
    first_run: date
    defense: date
    last_report: date
    rows: list[tuple[date, date]]       # (день календаря, дата отчёта, которую обработает запуск)
    verdict: Verdict


def plan_dates(first_run: date, last_report: date, defense: date = DEFENSE,
               replay_start: date | None = None, margin: int = 2) -> Plan:
    """Запуск раз в сутки: в день first_run + i обрабатывается отчёт replay_start + i.

    Если replay_start не задан, берётся такой, чтобы к защите оставалось margin дней истории:
    история не кончится, даже если защиту сдвинут на пару дней.
    """
    span = (defense - first_run).days
    if replay_start is None:
        replay_start = last_report - timedelta(days=span + margin)
    rows = []
    day, report = first_run, replay_start
    while day <= defense:
        rows.append((day, report))
        day += timedelta(days=1)
        report += timedelta(days=1)
    v = Verdict()
    at_defense = replay_start + timedelta(days=span)
    if at_defense > last_report:
        ended = first_run + timedelta(days=(last_report - replay_start).days)
        v.add(FAIL, f"история кончится {ended:%d.%m.%Y}, раньше защиты {defense:%d.%m.%Y}: "
                    f"возьмите PRIME_REPLAY_START не позже {last_report - timedelta(days=span):%Y-%m-%d}")
    else:
        v.add(OK, f"в день защиты будет обработан отчёт на {at_defense:%d.%m.%Y}; "
                  f"история кончится через {(last_report - at_defense).days} дн. после защиты")
    auto_days = span  # запуски до дня защиты, не считая его
    if auto_days < RUN_LOG_DAYS:
        v.add(FAIL, f"до защиты только {auto_days} дн. автоматических запусков, нужно {RUN_LOG_DAYS}: "
                    f"первый плановый запуск должен быть не позже {defense - timedelta(days=RUN_LOG_DAYS):%d.%m.%Y}")
    else:
        v.add(OK, f"до защиты {auto_days} дн. автоматических запусков (нужно не меньше {RUN_LOG_DAYS})")
    if first_run > date.today() + timedelta(days=400) or replay_start < date(2025, 1, 1):
        v.add(WARN, "проверьте даты: они далеко от учебной истории")
    return Plan(replay_start, first_run, defense, last_report, rows, v)


def cmd_plan(args) -> int:
    history = _config()["history"]
    last = date.fromisoformat(history["last_report_date"])
    start = date.fromisoformat(args.replay_start) if args.replay_start else None
    p = plan_dates(date.fromisoformat(args.first_run), last, date.fromisoformat(args.defense), start, args.margin)
    print(f"PRIME_REPLAY_START={p.replay_start:%Y-%m-%d}\n")
    print("День сервера   →  дата отчёта (данные за предыдущий день)")
    for day, report in p.rows:
        mark = "  ← защита" if day == p.defense else ""
        tail = "  (история кончилась, запуск ничего не делает)" if report > p.last_report else ""
        print(f"  {day:%d.%m.%Y}  →  {report:%d.%m.%Y}{tail}{mark}")
    print()
    print(p.verdict.render())
    return 1 if p.verdict.failed else 0


# ---------------------------------------------------------------------------
# units: юниты systemd с путями сервера
# ---------------------------------------------------------------------------

_SAFE = re.compile(r"^[A-Za-z0-9_./-]+$")


def render_units(user: str, app_dir: str, at: str = "09:00", tz: str = "Europe/Moscow") -> dict[str, str]:
    """Взять schedule/prime-replay.{service,timer} и подставить пользователя, папку и время."""
    if user == "root" or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
        raise ValueError("пользователь должен быть отдельным и не root")
    if not app_dir.startswith("/") or not _SAFE.match(app_dir) or ".." in app_dir.split("/"):
        raise ValueError("папка проекта — абсолютный путь из латиницы, цифр и / . _ -")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
        raise ValueError("время запуска в формате ЧЧ:ММ")
    if not re.fullmatch(r"[A-Za-z_]+(/[A-Za-z_+-]+)*", tz):
        raise ValueError("часовой пояс в формате Europe/Moscow")
    app_dir = app_dir.rstrip("/")
    service = (SCHEDULE / "prime-replay.service").read_text(encoding="utf-8").replace("\r\n", "\n")
    timer = (SCHEDULE / "prime-replay.timer").read_text(encoding="utf-8").replace("\r\n", "\n")
    service = re.sub(r"(?m)^User=.*$", f"User={user}", service)
    service = re.sub(r"(?m)^WorkingDirectory=.*$", f"WorkingDirectory={app_dir}", service)
    service = re.sub(r"(?m)^ExecStart=.*$", f"ExecStart={app_dir}/.venv/bin/prime replay", service)
    timer = re.sub(r"(?m)^OnCalendar=.*$", f"OnCalendar=*-*-* {at}:00 {tz}", timer)
    timer = re.sub(r"(?m)^Description=.*$", f"Description=PRIME daily at {at} {tz}", timer)
    return {"prime-replay.service": service, "prime-replay.timer": timer}


def check_units(units: dict[str, str]) -> Verdict:
    """Что должно быть в юнитах, чтобы выполнялись требования к автономной работе."""
    v = Verdict()
    s, t = units["prime-replay.service"], units["prime-replay.timer"]
    need = {
        "Type=oneshot": "запуск отрабатывает и завершается",
        "Environment=PRIME_RUN_SOURCE=schedule": "плановые запуски отличаются в журнале",
        "After=network-online.target": "запуск после появления сети",
    }
    for line, why in need.items():
        v.add(OK if line in s else FAIL, f"service: {line} — {why}")
    v.add(OK if re.search(r"(?m)^ExecStart=/\S+/\.venv/bin/prime replay$", s) else FAIL,
          "service: ExecStart — prime replay из .venv проекта")
    v.add(OK if re.search(r"(?m)^User=(?!root$)\S+$", s) else FAIL, "service: User — не root")
    v.add(OK if "Persistent=true" in t else FAIL, "timer: Persistent=true — пропущенный запуск догоняется после включения")
    v.add(OK if "WantedBy=timers.target" in t else FAIL, "timer: WantedBy=timers.target — переживает перезагрузку")
    v.add(OK if re.search(r"(?m)^OnCalendar=\*-\*-\* \d\d:\d\d:00", t) else FAIL, "timer: запуск раз в сутки")
    text = s + t
    leaked = re.search(r"(?i)(TELEGRAM_TOKEN|PRIME_DSN|password|passwd)\s*=", text)
    v.add(FAIL if leaked else OK, "в юнитах нет паролей и токенов (они только в .env)")
    return v


def cmd_units(args) -> int:
    try:
        units = render_units(args.user, args.dir, args.at, args.tz)
    except ValueError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    v = check_units(units)
    print(v.render())
    if v.failed:
        return 1
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, text in units.items():
        (out / name).write_text(text, encoding="utf-8", newline="\n")
        print(f"записан {out / name}")
    return 0


# ---------------------------------------------------------------------------
# runs: журнал автоматических запусков
# ---------------------------------------------------------------------------

@dataclass
class Run:
    run_id: int
    command: str
    report_date: date | None
    started: datetime
    status: str
    source: str
    error: str | None = None


def read_runs(db_path: Path) -> list[Run]:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select run_id, command, report_date, started_at, status, coalesce(source, 'manual'), error "
            "from runs order by run_id").fetchall()
    finally:
        conn.close()
    return [Run(r[0], r[1], date.fromisoformat(r[2]) if r[2] else None, datetime.fromisoformat(r[3]),
                r[4], r[5], r[6]) for r in rows]


def assess_runs(runs: list[Run], today: date, days: int = RUN_LOG_DAYS, boot: datetime | None = None,
                last_report: date | None = None, defense: date = DEFENSE) -> Verdict:
    """Требования раздела 9: replay по расписанию каждый день, ошибки видны, после сбоя — с первого
    необработанного дня. Смотрим последние `days` календарных дней сервера, считая сегодняшний,
    если плановый запуск сегодня уже был, и вчерашний иначе."""
    v = Verdict()
    sched = [r for r in runs if r.source == "schedule" and r.command == "replay"]
    by_day: dict[date, list[Run]] = defaultdict(list)
    for r in sched:
        by_day[r.started.date()].append(r)
    good = {d for d, rs in by_day.items() if any(r.status in ("ok", "partial") for r in rs)}
    end = today if today in by_day else today - timedelta(days=1)
    window = [end - timedelta(days=i) for i in range(days - 1, -1, -1)]
    missing = [d for d in window if d not in good]
    if not sched:
        v.add(FAIL, "плановых запусков replay (source=schedule) в журнале нет")
        return v
    if missing:
        v.add(FAIL, f"нет успешного планового запуска за {len(missing)} из {days} дн.: "
                    + ", ".join(f"{d:%d.%m}" for d in missing))
    else:
        v.add(OK, f"плановые запуски есть за каждый из {days} дн. ({window[0]:%d.%m}–{window[-1]:%d.%m})")
    streak, d = 0, end
    while d in good:
        streak += 1
        d -= timedelta(days=1)
    v.add(OK if streak >= days else WARN, f"подряд без пропусков: {streak} дн.")
    errors = [r for r in sched if r.status == "error" and r.started.date() >= window[0]]
    for r in errors:
        v.add(WARN, f"запуск {r.run_id} {r.started:%d.%m %H:%M} упал: {r.error or 'без описания'} "
                    f"(дата отчёта {r.report_date or '—'})")
    if any(r.status == "running" for r in sched if r.started.date() < end):
        v.add(WARN, "есть запуски в статусе running: процесс был убит, проверьте journalctl")
    # После сбоя replay продолжает с первого необработанного дня: успешные даты отчётов идут подряд.
    done = [r.report_date for r in sched if r.status in ("ok", "partial") and r.report_date]
    gaps = [(a, b) for a, b in zip(done, done[1:]) if (b - a).days != 1]
    if gaps:
        v.add(FAIL, "даты отчётов плановых запусков идут не подряд: "
                    + ", ".join(f"{a:%d.%m}→{b:%d.%m}" for a, b in gaps[:5]))
    elif done:
        v.add(OK, f"даты отчётов идут подряд: {done[0]:%d.%m.%Y} … {done[-1]:%d.%m.%Y}")
    last = max(sched, key=lambda r: r.started)
    v.add(OK, f"последний плановый запуск: {last.started:%d.%m.%Y %H:%M %z}, статус {last.status}")
    if boot is not None:
        after = [r for r in sched if r.started >= boot]
        v.add(OK if after else WARN,
              f"после перезагрузки {boot:%d.%m %H:%M}: " + (f"плановых запусков {len(after)}" if after else
              "плановых запусков ещё не было — проверьте после ближайшего времени запуска"))
    if last_report and done and today < defense:
        projected = done[-1] + timedelta(days=(defense - today).days)
        v.add(OK if projected <= last_report else FAIL,
              f"к защите {defense:%d.%m} replay дойдёт до {min(projected, last_report):%d.%m.%Y}"
              + ("" if projected <= last_report else " и раньше остановится: история кончится до защиты"))
    manual = [r for r in runs if r.source != "schedule" and r.command == "replay" and r.started.date() >= window[0]]
    if manual:
        v.add(WARN, f"ручных replay за период: {len(manual)}. На защите их стоит объяснить "
                    "(после включения таймера replay руками запускать не нужно)")
    return v


def runs_table(runs: list[Run], since: date) -> str:
    lines = ["| № | Начало | Команда | Дата отчёта | Статус | Источник | Ошибка |", "|---:|---|---|---|---|---|---|"]
    for r in runs:
        if r.started.date() >= since:
            lines.append(f"| {r.run_id} | {r.started:%Y-%m-%d %H:%M %z} | {r.command} | {r.report_date or ''} | "
                         f"{r.status} | {r.source} | {r.error or ''} |")
    return "\n".join(lines)


def _db_path() -> Path:
    raw = os.environ.get("PRIME_DB_PATH") or _config()["storage"]["db_path"]
    p = Path(raw)
    return p if p.is_absolute() else ROOT / p


def cmd_runs(args) -> int:
    path = Path(args.db) if args.db else _db_path()
    if not path.exists():
        print(f"Хранилища {path} нет: система ещё ни разу не запускалась")
        return 1
    runs = read_runs(path)
    today = date.fromisoformat(args.today) if args.today else date.today()
    # uptime -s печатает местное время без пояса: astimezone() считает его местным.
    boot = datetime.fromisoformat(args.boot).astimezone() if args.boot else None
    last_report = date.fromisoformat(_config()["history"]["last_report_date"])
    v = assess_runs(runs, today, args.days, boot, last_report)
    if args.markdown:
        print(runs_table(runs, today - timedelta(days=args.days + 7)) + "\n")
    print(v.render())
    return 1 if v.failed else 0


# ---------------------------------------------------------------------------
# rehearse: проверочные даты задания в песочнице
# ---------------------------------------------------------------------------

# Ожидания из приложения задания («Проверочные даты») в виде признаков в тексте отчёта.
# Это приёмочная проверка, а не бизнес-логика: правила системы о датах ничего не знают.
EXPECT: dict[str, dict[str, list[str]]] = {
    "2026-03-02": {"has": ["🚨", "Главный фактор: средний платёж"], "not": ["⛔"]},
    "2026-04-16": {"has": ["⛔", "сбой выгрузки"], "not": ["🚨"]},
    "2026-06-10": {"has": ["✅"], "not": ["🚨", "⛔", "🔁"]},
    "2026-08-23": {"has": ["🚨", "отмен", "partner_telecom"], "not": ["⛔"]},
    "2026-08-24": {"has": ["🔁 Продолжается"], "not": ["⛔", "🚨 Тревога: рост отмен"]},
    "2026-08-31": {"has": ["⛔", "Неполная выгрузка"], "not": ["🚨"]},
}


def check_text(report_date: str, text: str) -> list[str]:
    rules = EXPECT[report_date]
    problems = [f"нет «{m}»" for m in rules["has"] if m not in text]
    problems += [f"лишнее «{m}»" for m in rules["not"] if m in text]
    return problems


def sandbox_config(text: str, folder: Path) -> str:
    """Тот же config.toml, но хранилище, отчёты и журнал — внутри песочницы."""
    paths = {"db_path": folder / "prime.sqlite", "reports_dir": folder / "reports", "log_file": folder / "prime.log"}
    for key, value in paths.items():
        text, n = re.subn(rf'(?m)^{key}\s*=\s*"[^"]*"', f'{key} = "{value.as_posix()}"', text)
        if n != 1:
            raise ValueError(f"в config.toml не найден параметр {key}")
    return text


def cmd_rehearse(args) -> int:
    dates = args.dates or list(EXPECT)
    unknown = [d for d in dates if d not in EXPECT]
    if unknown:
        print(f"Нет ожиданий для дат: {', '.join(unknown)}. Есть: {', '.join(EXPECT)}", file=sys.stderr)
        return 2
    src = Path(args.db) if args.db else _db_path()
    keep = Path(args.keep) if args.keep else None
    folder = keep or Path(tempfile.mkdtemp(prefix="prime-rehearse-"))
    folder.mkdir(parents=True, exist_ok=True)
    try:
        if src.exists():  # согласованная копия, даже если хранилище сейчас пишется
            with sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True) as a, sqlite3.connect(folder / "prime.sqlite") as b:
                a.backup(b)
        config = folder / "config.toml"
        base = Path(os.environ.get("PRIME_CONFIG") or ROOT / "config.toml").read_text(encoding="utf-8")
        config.write_text(sandbox_config(base, folder), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "PRIME_DB_PATH")}
        env.update(PRIME_CONFIG=str(config), PRIME_RUN_SOURCE="test", PYTHONUTF8="1", MPLBACKEND="Agg",
                   TELEGRAM_TOKEN="", TELEGRAM_CHAT_ID="")
        # Тот же интерпретатор, которым запущен помощник (uv run → .venv проекта).
        prime = [sys.executable, "-c", "import sys; from prime.cli import main; sys.argv[0] = 'prime'; main()"]
        failed = 0
        for d in dates:
            cmd = prime + ["report", "--date", d, "--no-send", "--no-external", "--print"]
            res = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
                                 timeout=args.timeout)
            problems = [f"код завершения {res.returncode}"] if res.returncode not in (0, 3) else []
            problems += check_text(d, res.stdout)
            status = "OK  " if not problems else "FAIL"
            print(f"[{status}] {d}" + ("" if not problems else ": " + "; ".join(problems)))
            if problems:
                failed += 1
                if args.verbose:
                    print(res.stdout[-3000:], res.stderr[-2000:], sep="\n")
        print(f"\nПесочница: {folder}" if keep else "\nПесочница удалена; рабочее хранилище не менялось")
        return 1 if failed else 0
    finally:
        if not keep:
            shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------------------
# secrets: значения .env не попали в Git
# ---------------------------------------------------------------------------

TOKEN_RE = re.compile(rb"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")          # вид токена Telegram-бота
DSN_RE = re.compile(rb"postgres(?:ql)?(?:\+\w+)?://[^:\s/@]+:([^@\s]+)@")
PLACEHOLDERS = {x.encode() for x in ("пароль", "password", "PASSWORD", "<пароль>", "<password>", "***", "секрет")}


def env_secrets(env_file: Path) -> dict[str, str]:
    """Секретные значения из .env (для поиска, не для печати)."""
    out = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key == "TELEGRAM_TOKEN" and value:
            out[key] = value
        if key == "PRIME_DSN" and value:
            m = DSN_RE.search(value.encode())
            if m:
                out["пароль из PRIME_DSN"] = m.group(1).decode()
    return out


def scan_blobs(blobs: dict[str, bytes], secrets: dict[str, str]) -> Verdict:
    """blobs: имя → содержимое. Ищем сами значения секретов и всё, что похоже на токен или DSN с паролем."""
    v = Verdict()
    found = False
    for name, data in blobs.items():
        for label, value in secrets.items():
            if len(value) >= 6 and value.encode() in data:
                v.add(FAIL, f"{name}: найдено значение «{label}»")
                found = True
        if TOKEN_RE.search(data):
            v.add(FAIL, f"{name}: строка похожа на токен Telegram")
            found = True
        for m in DSN_RE.finditer(data):
            if m.group(1) not in PLACEHOLDERS:
                v.add(FAIL, f"{name}: строка подключения с паролем")
                found = True
                break
    if not found:
        v.add(OK, f"секретов не найдено (проверено объектов: {len(blobs)})")
    return v


# Каталоги, которых нет в Git: окружение, кэши, база, журналы, отчёты, копии, доказательства.
NOT_SOURCE = {".venv", ".git", "__pycache__", ".pytest_cache", ".ruff_cache", "data", "logs",
              "reports", "backups", "evidence"}


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def cmd_secrets(args) -> int:
    v = Verdict()
    env_file = ROOT / ".env"
    secrets = env_secrets(env_file) if env_file.exists() else {}
    if env_file.exists():
        mode = env_file.stat().st_mode & 0o777
        v.add(OK if mode == 0o600 else FAIL, f".env: права {mode:o} (нужно 600)")
    else:
        v.add(WARN, ".env нет: проверяю только шаблоны в истории")
    if not (ROOT / ".git").exists():
        v.add(WARN, "это не клон Git: историю проверить нельзя, проверяю файлы проекта")
        blobs = {str(p.relative_to(ROOT)): p.read_bytes() for p in ROOT.rglob("*")
                 if p.is_file() and not NOT_SOURCE & set(p.relative_to(ROOT).parts)
                 and p.name != ".env" and p.suffix != ".pyc" and p.stat().st_size < 5_000_000}
    else:
        tracked = _git("ls-files", "-z").split(b"\0")
        v.add(FAIL if b".env" in tracked else OK, ".env не под Git")
        ignored = subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=ROOT).returncode == 0
        v.add(OK if ignored else FAIL, ".env указан в .gitignore")
        blobs = {}
        for chunk in _git("log", "--all", "-p", "--no-color", "--format=%x00%h").split(b"\0"):
            if chunk.strip():
                sha, _, diff = chunk.partition(b"\n")
                blobs[f"коммит {sha.decode()}"] = diff
        blobs.update({f.decode(): (ROOT / f.decode()).read_bytes() for f in tracked
                      if f and (ROOT / f.decode()).is_file()})
    for f in scan_blobs(blobs, secrets).findings:
        v.add(f.level, f.text)
    print(v.render())
    return 1 if v.failed else 0


def cmd_scan(args) -> int:
    env_file = ROOT / ".env"
    secrets = env_secrets(env_file) if env_file.exists() else {}
    blobs = {}
    for raw in args.paths:
        p = Path(raw)
        files = [f for f in p.rglob("*") if f.is_file()] if p.is_dir() else [p]
        blobs.update({str(f): f.read_bytes() for f in files})
    v = scan_blobs(blobs, secrets)
    print(v.render())
    return 1 if v.failed else 0


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="server_tools", description="Помощники выкладки ПРАЙМ на сервер")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("plan", help="стартовая дата replay под дату первого планового запуска")
    a.add_argument("--first-run", required=True, help="день первого планового запуска, ГГГГ-ММ-ДД")
    a.add_argument("--defense", default=DEFENSE.isoformat())
    a.add_argument("--replay-start", help="проверить свою дату вместо рекомендованной")
    a.add_argument("--margin", type=int, default=2, help="запас дней истории после защиты")
    a = sub.add_parser("units", help="юниты systemd с путями сервера")
    a.add_argument("--user", default="prime")
    a.add_argument("--dir", required=True, help="абсолютный путь к проекту на сервере")
    a.add_argument("--at", default="09:00")
    a.add_argument("--tz", default="Europe/Moscow")
    a.add_argument("--out", required=True)
    a = sub.add_parser("runs", help="журнал автоматических запусков")
    a.add_argument("--days", type=int, default=RUN_LOG_DAYS)
    a.add_argument("--db", help="путь к хранилищу (по умолчанию из config.toml / PRIME_DB_PATH)")
    a.add_argument("--today", help="считать сегодняшним этот день (для проверки)")
    a.add_argument("--markdown", action="store_true", help="напечатать таблицу запусков")
    a.add_argument("--boot", help="время загрузки сервера (uptime -s), ISO: был ли запуск после перезагрузки")
    a = sub.add_parser("rehearse", help="проверочные даты в песочнице, без Telegram")
    a.add_argument("dates", nargs="*")
    a.add_argument("--db", help="хранилище-источник для копии")
    a.add_argument("--keep", help="оставить песочницу в этой папке")
    a.add_argument("--timeout", type=int, default=600)
    a.add_argument("-v", "--verbose", action="store_true")
    sub.add_parser("secrets", help="значения .env не попали в Git")
    a = sub.add_parser("scan", help="в этих файлах нет значений из .env и строк, похожих на секреты")
    a.add_argument("paths", nargs="+")
    args = p.parse_args(argv)
    return {"plan": cmd_plan, "units": cmd_units, "runs": cmd_runs, "rehearse": cmd_rehearse,
            "secrets": cmd_secrets, "scan": cmd_scan}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())

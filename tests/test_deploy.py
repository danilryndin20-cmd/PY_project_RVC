"""Комплект выкладки deploy/: план дат, юниты systemd, журнал запусков, поиск секретов, скрипты.

Сеть, systemd и настоящий .env не нужны: всё проверяется на временных файлах.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from prime import store

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"

spec = importlib.util.spec_from_file_location("server_tools", DEPLOY / "server_tools.py")
st = importlib.util.module_from_spec(spec)
sys.modules["server_tools"] = st
spec.loader.exec_module(st)

LAST = date(2026, 8, 31)
MSK = timezone(timedelta(hours=3))


def levels(verdict) -> list[str]:
    return [f.level for f in verdict.findings]


def texts(verdict) -> str:
    return "\n".join(f.text for f in verdict.findings)


# --- plan ------------------------------------------------------------------

def test_plan_recommends_start_that_lasts_past_defense():
    p = st.plan_dates(date(2026, 12, 18), LAST)
    assert p.replay_start == date(2026, 8, 21)
    assert p.rows[0] == (date(2026, 12, 18), date(2026, 8, 21))
    assert p.rows[-1] == (date(2026, 12, 26), date(2026, 8, 29))
    assert not p.verdict.failed


def test_plan_fails_when_history_ends_before_defense():
    p = st.plan_dates(date(2026, 12, 18), LAST, replay_start=date(2026, 8, 25))
    assert p.verdict.failed
    assert "не позже 2026-08-23" in texts(p.verdict)


def test_plan_fails_when_less_than_seven_days_of_runs():
    p = st.plan_dates(date(2026, 12, 21), LAST)
    assert p.verdict.failed
    assert "не позже 19.12.2026" in texts(p.verdict)


def test_plan_cli_prints_env_line(capsys):
    assert st.main(["plan", "--first-run", "2026-12-18"]) == 0
    assert "PRIME_REPLAY_START=2026-08-21" in capsys.readouterr().out


# --- units -----------------------------------------------------------------

def test_units_render_server_paths_and_pass_checks():
    units = st.render_units("prime", "/home/prime/prime-monitor/", "08:40")
    s, t = units["prime-replay.service"], units["prime-replay.timer"]
    assert "User=prime\n" in s
    assert "WorkingDirectory=/home/prime/prime-monitor\n" in s
    assert "ExecStart=/home/prime/prime-monitor/.venv/bin/prime replay\n" in s
    assert "OnCalendar=*-*-* 08:40:00 Europe/Moscow" in t
    assert "\r" not in s + t
    assert not st.check_units(units).failed


@pytest.mark.parametrize("user, folder, at", [
    ("root", "/home/prime/app", "09:00"),
    ("prime", "relative/app", "09:00"),
    ("prime", "/home/prime/../root", "09:00"),
    ("prime", "/home/prime/app; rm -rf /", "09:00"),
    ("prime", "/home/prime/app", "25:00"),
])
def test_units_reject_unsafe_parameters(user, folder, at):
    with pytest.raises(ValueError):
        st.render_units(user, folder, at)


def test_unit_checks_catch_missing_persistent_and_secrets():
    units = st.render_units("prime", "/home/prime/prime-monitor")
    broken = dict(units)
    broken["prime-replay.timer"] = units["prime-replay.timer"].replace("Persistent=true\n", "")
    assert st.check_units(broken).failed
    leaky = dict(units)
    leaky["prime-replay.service"] += "Environment=TELEGRAM_TOKEN=123\n"
    assert st.check_units(leaky).failed


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="нет systemd-analyze")
def test_timer_calendar_is_valid_for_systemd():
    timer = st.render_units("prime", "/home/prime/prime-monitor", "08:40")["prime-replay.timer"]
    spec = next(line.split("=", 1)[1] for line in timer.splitlines() if line.startswith("OnCalendar="))
    res = subprocess.run(["systemd-analyze", "calendar", spec], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "08:40:00" in res.stdout


# --- runs ------------------------------------------------------------------

def make_store(tmp_path: Path, rows: list[tuple]) -> Path:
    """rows: (command, report_date, started_at, status, source, error). Схема — настоящая, из store.connect."""
    db = tmp_path / "prime.sqlite"
    conn = store.connect(db)
    conn.executemany("insert into runs (command, report_date, started_at, status, source, error) "
                     "values (?, ?, ?, ?, ?, ?)", rows)
    conn.close()
    return db


def daily(first_day: date, n: int, first_report: date, skip: set[int] = frozenset(), source="schedule"):
    rows = []
    report = first_report
    for i in range(n):
        if i in skip:
            continue
        started = datetime.combine(first_day + timedelta(days=i), datetime.min.time(), MSK).replace(hour=9)
        rows.append(("replay", report.isoformat(), started.isoformat(), "ok", source, None))
        report += timedelta(days=1)
    return rows


def test_runs_seven_scheduled_days_pass(tmp_path):
    db = make_store(tmp_path, daily(date(2026, 12, 18), 8, date(2026, 8, 21)))
    v = st.assess_runs(st.read_runs(db), date(2026, 12, 25), last_report=LAST)
    assert not v.failed, v.render()
    assert "к защите 26.12 replay дойдёт до 29.08.2026" in texts(v)


def test_runs_missing_day_fails(tmp_path):
    db = make_store(tmp_path, daily(date(2026, 12, 18), 8, date(2026, 8, 21), skip={4}))
    v = st.assess_runs(st.read_runs(db), date(2026, 12, 25))
    assert v.failed
    assert "22.12" in texts(v)


def test_runs_manual_only_fail(tmp_path):
    db = make_store(tmp_path, daily(date(2026, 12, 18), 8, date(2026, 8, 21), source="manual"))
    assert st.assess_runs(st.read_runs(db), date(2026, 12, 25)).failed


def test_runs_failure_then_resume_same_report_date(tmp_path):
    """После сбоя следующий запуск берёт тот же день: даты отчётов идут подряд, сбой виден как WARN."""
    rows = daily(date(2026, 12, 18), 8, date(2026, 8, 21))
    crashed = ("replay", rows[3][1], (datetime.fromisoformat(rows[3][2]) - timedelta(hours=1)).isoformat(),
               "error", "schedule", "OperationalError")
    rows.insert(3, crashed)
    v = st.assess_runs(st.read_runs(make_store(tmp_path, rows)), date(2026, 12, 25))
    assert not v.failed, v.render()
    assert "WARN" in levels(v) and "OperationalError" in texts(v)


def test_runs_skipped_report_date_fails(tmp_path):
    rows = daily(date(2026, 12, 18), 8, date(2026, 8, 21))
    command, _, started, status, source, error = rows[5]
    rows[5] = (command, "2026-09-30", started, status, source, error)
    v = st.assess_runs(st.read_runs(make_store(tmp_path, rows)), date(2026, 12, 25))
    assert v.failed and "не подряд" in texts(v)


def test_runs_projection_fails_when_history_ends_before_defense(tmp_path):
    db = make_store(tmp_path, daily(date(2026, 12, 12), 8, date(2026, 8, 24)))
    v = st.assess_runs(st.read_runs(db), date(2026, 12, 19), last_report=LAST)
    assert v.failed and "история кончится до защиты" in texts(v)


def test_runs_after_reboot(tmp_path):
    db = make_store(tmp_path, daily(date(2026, 12, 18), 8, date(2026, 8, 21)))
    runs = st.read_runs(db)
    early = datetime(2026, 12, 22, 3, 0, tzinfo=MSK)
    late = datetime(2026, 12, 25, 12, 0, tzinfo=MSK)
    assert "плановых запусков 4" in texts(st.assess_runs(runs, date(2026, 12, 25), boot=early))
    assert "ещё не было" in texts(st.assess_runs(runs, date(2026, 12, 25), boot=late))


def test_runs_cli_markdown(tmp_path, capsys):
    db = make_store(tmp_path, daily(date(2026, 12, 18), 8, date(2026, 8, 21)))
    code = st.main(["runs", "--db", str(db), "--today", "2026-12-25", "--markdown", "--boot", "2026-12-20 08:00:00"])
    out = capsys.readouterr().out
    assert code == 0
    assert "| replay | 2026-08-21 | ok | schedule |" in out


# --- secrets ----------------------------------------------------------------

# Фиктивные секреты собираются из частей: иначе этот файл сам выглядел бы как утечка
# и проверка `server_tools.py secrets` на сервере падала бы на нём.
FAKE_TOKEN = "987654321" + ":" + "AAH" + "x" * 33
FAKE_DSN = "postgresql+psycopg://student" + ":" + "S3cretPass" + "@db.example:5432/prime"


def test_env_secrets_and_scan(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"PRIME_DSN={FAKE_DSN}\nTELEGRAM_TOKEN={FAKE_TOKEN}\n# коммент\nTELEGRAM_CHAT_ID=1\n",
                   encoding="utf-8")
    secrets = st.env_secrets(env)
    assert set(secrets) == {"TELEGRAM_TOKEN", "пароль из PRIME_DSN"}
    clean = {"README": "postgresql+psycopg://пользователь:пароль@хост:порт/база".encode()}
    assert not st.scan_blobs(clean, secrets).failed
    leaked = {"notes.txt": b"password is S3cretPass"}
    v = st.scan_blobs(leaked, secrets)
    assert v.failed and "S3cretPass" not in v.render()      # значение не печатается
    assert st.scan_blobs({"x": f"token {FAKE_TOKEN}".encode()}, {}).failed
    assert st.scan_blobs({"x": ("postgresql://u" + ":realpass" + "@h/db").encode()}, {}).failed


def test_project_files_have_no_secrets():
    files = [p for p in ROOT.rglob("*") if p.is_file()
             and not st.NOT_SOURCE & set(p.relative_to(ROOT).parts)
             and p.name != ".env" and p.suffix != ".pyc" and p.stat().st_size < 5_000_000]
    v = st.scan_blobs({str(p.relative_to(ROOT)): p.read_bytes() for p in files}, {})
    assert not v.failed, v.render()


def test_gitignore_keeps_secrets_and_runtime_out():
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    for entry in (".env", "data/", "logs/", "reports/", "backups/", "evidence/"):
        assert entry in ignore, entry
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for line in example.splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key in ("PRIME_DSN", "TELEGRAM_TOKEN"):
                assert value.strip() == "", f"{key} в шаблоне должен быть пустым"


# --- rehearse ---------------------------------------------------------------

def test_sandbox_config_moves_storage_only(tmp_path):
    base = (ROOT / "config.toml").read_text(encoding="utf-8")
    text = st.sandbox_config(base, tmp_path)
    assert f'db_path = "{(tmp_path / "prime.sqlite").as_posix()}"' in text
    assert f'reports_dir = "{(tmp_path / "reports").as_posix()}"' in text
    assert f'log_file = "{(tmp_path / "prime.log").as_posix()}"' in text
    assert text.count("[[anomalies.rules]]") == base.count("[[anomalies.rules]]")
    with pytest.raises(ValueError):
        st.sandbox_config("[storage]\n", tmp_path)


def test_rehearsal_expectations_match_check_dates():
    ok = "🚨 Тревога: рост отмен подписок\nКанал partner_telecom"
    assert st.check_text("2026-08-23", ok) == []
    assert st.check_text("2026-08-23", "✅ Аномалий нет") != []
    assert st.check_text("2026-08-31", "⛔ Неполная выгрузка\n🚨") == ["лишнее «🚨»"]
    assert st.check_text("2026-06-10", "✅ Аномалий нет") == []


# --- скрипты ----------------------------------------------------------------

SCRIPTS = sorted(DEPLOY.glob("*.sh"))


def test_all_scripts_present():
    names = {p.name for p in SCRIPTS}
    assert {"01-bootstrap.sh", "02-install.sh", "03-preflight.sh", "04-enable-timer.sh",
            "check.sh", "update.sh", "evidence.sh"} <= names


def test_runbook_matches_scripts():
    """RUNBOOK — инструкция для того, кто выкладывает: каждый скрипт описан, каждая ссылка существует."""
    import re
    runbook = (ROOT / "deploy" / "RUNBOOK.md").read_text(encoding="utf-8")
    for script in SCRIPTS:
        assert f"deploy/{script.name}" in runbook, script.name
    for ref in set(re.findall(r"deploy/([\w.-]+\.(?:sh|py))", runbook)):
        assert (ROOT / "deploy" / ref).exists(), ref
    for sub in set(re.findall(r"server_tools\.py (\w+)", runbook)):
        assert sub in {"plan", "units", "runs", "rehearse", "secrets", "scan"}, sub


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script_syntax_and_safety(script):
    # В Windows системный bash.exe запускает WSL, где путь диска C: недоступен в таком виде.
    bash = shutil.which("bash")
    if sys.platform == "win32" and (git := shutil.which("git")):
        candidate = Path(git).resolve().parents[1] / "bin" / "bash.exe"
        if candidate.is_file():
            bash = str(candidate)
    assert bash, "Для проверки deploy установите Bash или Git for Windows"
    result = subprocess.run([bash, "-n", script.name], cwd=script.parent, capture_output=True)
    assert result.returncode == 0, result.stderr
    text = script.read_text(encoding="utf-8")
    assert "\r" not in text, "переводы строк Windows сломают bash"
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text or (script.name == "check.sh" and "set -uo pipefail" in text)
    for bad in ("cat .env", "echo $TELEGRAM_TOKEN", "echo $PRIME_DSN", "set -x", "* * * * *"):
        assert bad not in text, bad


@pytest.mark.skipif(not shutil.which("shellcheck"), reason="нет shellcheck")
def test_shellcheck_clean():
    res = subprocess.run(["shellcheck", "-S", "warning", *map(str, SCRIPTS)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout

"""Настройки: несекретное — из config.toml, секреты — из .env.

Пароль от базы и токен бота читаются только из переменных окружения (.env),
в объекте настроек они помечены repr=False: даже если напечатать настройки
целиком, секретов на экране и в журнале не будет.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine

ROOT = Path(__file__).resolve().parents[2] #PY_project_RVC

#@dataclass — это декоратор, который позволяет автоматически создавать некоторые стандартные методы класса
@dataclass(frozen=True)
class Rule:
    """Правило поиска аномалий из config.toml."""

    name: str
    title: str
    metric: str
    direction: str  # up | down | both
    k: float
    min_rel: float
    min_abs: float
    hint: str

#Благодаря этому классу мы можем передавать между функциями один объект settings, а не двадцать отдельных параметров
@dataclass(frozen=True)
class Settings:
    root: Path
    db_path: Path
    reports_dir: Path
    log_file: Path
    schema: str
    statement_timeout_s: int
    first_day: date
    last_report_date: date
    replay_start: date
    lookback_days: int
    external_enabled: bool
    currencies: tuple[str, ...]
    moex_index: str
    checks: dict
    baseline_weeks: int
    close_after_days: int
    rules: tuple[Rule, ...]
    telegram_chat_id: str
    dsn: str = field(repr=False)#строка подключения и токен не будут отображены
    telegram_token: str = field(repr=False) #строка подключения и токен не будут отображены

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_token and self.telegram_chat_id)


def _date(value: str) -> date:
    return date.fromisoformat(value)


def load_settings(config_path: Path | None = None) -> Settings: #возвращает заполненный объект класса Settings
    """Прочитать config.toml и .env из корня проекта."""
    load_dotenv(ROOT / ".env")
    path = config_path or Path(os.environ.get("PRIME_CONFIG") or ROOT / "config.toml")
    with open(path, "rb") as file:
        raw = tomllib.load(file)

    schema = raw["database"]["schema"]
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        # Имя схемы подставляется в текст SQL как идентификатор — только безопасные символы.
        raise ValueError(f"Недопустимое имя схемы: {schema!r}")

    rules = tuple(
        Rule(
            name=r["name"],
            title=r["title"],
            metric=r["metric"],
            direction=r["direction"],
            k=float(r["k"]),
            min_rel=float(r["min_rel"]),
            min_abs=float(r["min_abs"]),
            hint=r["hint"],
        )
        for r in raw["anomalies"]["rules"]
    )

    def resolve(p: str) -> Path:
        candidate = Path(p)
        return candidate if candidate.is_absolute() else ROOT / candidate

    offline = os.environ.get("PRIME_OFFLINE") == "1"
    return Settings(
        root=ROOT,
        db_path=resolve(os.environ.get("PRIME_DB_PATH") or raw["storage"]["db_path"]),
        reports_dir=resolve(raw["storage"]["reports_dir"]),
        log_file=resolve(raw["storage"]["log_file"]),
        schema=schema,
        statement_timeout_s=int(raw["database"]["statement_timeout_s"]),
        first_day=_date(raw["history"]["first_day"]),
        last_report_date=_date(raw["history"]["last_report_date"]),
        replay_start=_date(os.environ.get("PRIME_REPLAY_START") or raw["history"]["replay_start"]),
        lookback_days=int(raw["history"]["lookback_days"]),
        external_enabled=bool(raw["external"]["enabled"]) and not offline,
        currencies=tuple(raw["external"]["currencies"]),
        moex_index=raw["external"]["moex_index"],
        checks=dict(raw["checks"]),
        baseline_weeks=int(raw["anomalies"]["baseline_weeks"]),
        close_after_days=int(raw["anomalies"]["close_after_days"]),
        rules=rules,
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID") or str(raw["telegram"]["chat_id"]),
        dsn=os.environ.get("PRIME_DSN", ""),
        telegram_token=os.environ.get("TELEGRAM_TOKEN", ""),
    )


def get_engine(settings: Settings) -> Engine:
    """Движок SQLAlchemy к учебной базе. Каждая сессия — в UTC и с тайм-аутом запроса."""
    if not settings.dsn:
        raise RuntimeError(
            "Не найдена переменная PRIME_DSN. Скопируйте .env.example в .env "
            "и впишите строку, которую выдал бот курса по команде /db."
        )
    options = f"-c timezone=UTC -c statement_timeout={settings.statement_timeout_s * 1000}"
    return create_engine(settings.dsn, pool_pre_ping=True, connect_args={"options": options})


def secrets(settings: Settings) -> list[str]:
    """Значения, которые нельзя показывать: пароль базы и токен бота.

    Журнал в log.py заменяет их на *** в любом сообщении, включая текст исключения. здесь только сбор секретных значений
    """
    found: list[str] = []
    if settings.dsn:
        password = urlsplit(settings.dsn.replace("postgresql+psycopg", "postgresql", 1)).password
        if password:
            found += [password, unquote(password)]
    if settings.telegram_token:
        found.append(settings.telegram_token)
    return [s for s in found if len(s) >= 4]

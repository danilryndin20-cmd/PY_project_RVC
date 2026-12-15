"""Внешний контекст: курсы Банка России и индекс МосБиржи на дату отчёта.

Зачем руководителю: отличить «упали мы» от «упал рынок». Подписка платится в рублях,
поэтому курс показывает фон для покупательной способности и расходов на зарубежных
партнёров, а индекс МосБиржи — общее настроение рынка за ту же неделю.

Правила:
* показатели берём на анализируемый день отчёта (вчера относительно даты отчёта),
  а не на сегодня: on_date — день, о котором спрашивали; дата из ответа ЦБ хранится отдельно;
* у МосБиржи в выходные торгов нет — берём последний торговый день не позже нужной даты;
* всё, что уже скачано, лежит в SQLite и повторно не запрашивается;
* если источник не ответил даже после повторов, отчёт всё равно формируется,
  а в нём написано, что внешних данных нет.
"""

from __future__ import annotations

import json
import os
import logging
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from prime import store
from prime.config import Settings
from prime.fetch import FetchError, get

log = logging.getLogger(__name__)

# Адреса можно переопределить в .env (CBR_URL, MOEX_URL): в некоторых сетях HTTPS к этим
# сайтам режется, а HTTP проходит. Читаем при вызове — .env к этому моменту уже загружен.
CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
MOEX_URL = "https://iss.moex.com/iss/history/engines/stock/markets/index/securities/{ticker}.json"


def _cbr_url() -> str:
    return os.environ.get("CBR_URL") or CBR_URL


def _moex_url() -> str:
    return os.environ.get("MOEX_URL") or MOEX_URL


@dataclass
class ExternalItem:
    item: str          # USD, CNY, IMOEX
    value: float | None
    prev_value: float | None  # неделей раньше
    note: str = ""

    @property
    def change(self) -> float | None:
        if self.value is None or not self.prev_value:
            return None
        return self.value / self.prev_value - 1


@dataclass
class ExternalContext:
    items: list[ExternalItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    enabled: bool = True

    @property
    def ok(self) -> bool:
        return self.enabled and not self.errors and all(i.value is not None for i in self.items)


# --------------------------------------------------------------------------- ЦБ

def parse_cbr(content: bytes, on_date: date, currencies: tuple[str, ...]) -> list[tuple[str, str, str, float]]:
    """Разобрать XML ЦБ: (on_date, currency, cbr_date, рублей за 1 единицу)."""
    try:
        root = ET.fromstring(content)  # байты: кодировку windows-1251 парсер прочтёт сам
        cbr_date = datetime.strptime(root.get("Date", ""), "%d.%m.%Y").date()
    except (ET.ParseError, ValueError) as error:
        raise FetchError(f"ответ ЦБ не разобран: {error}", attempts=1) from None
    rows = []
    for valute in root.iter("Valute"):
        code = valute.findtext("CharCode")
        if code not in currencies:
            continue
        vunit = valute.findtext("VunitRate")
        if vunit:
            rate = float(vunit.replace(",", "."))
        else:
            rate = float(valute.findtext("Value").replace(",", ".")) / int(valute.findtext("Nominal"))
        rows.append((on_date.isoformat(), code, cbr_date.isoformat(), rate))
    missing = set(currencies) - {r[1] for r in rows}
    if missing:
        raise FetchError(f"в ответе ЦБ нет валют {sorted(missing)}", attempts=1)
    return rows


def ensure_fx(conn: sqlite3.Connection, settings: Settings, day: date) -> None:
    have = conn.execute(
        "select count(*) from fx_rates where on_date = ?", (day.isoformat(),)
    ).fetchone()[0]
    if have >= len(settings.currencies):
        return
    content = get(_cbr_url(), {"date_req": day.strftime("%d/%m/%Y")})
    rows = parse_cbr(content, day, settings.currencies)
    with store.transaction(conn):
        conn.executemany(
            "insert into fx_rates (on_date, currency, cbr_date, rate) values (?, ?, ?, ?) "
            "on conflict (on_date, currency) do update set cbr_date = excluded.cbr_date, rate = excluded.rate",
            rows,
        )
    log.info("Курсы ЦБ на %s сохранены: %s", day, ", ".join(f"{r[1]}={r[3]:.4f} (дата ЦБ {r[2]})" for r in rows))


def fx_rate(conn: sqlite3.Connection, day: date, currency: str) -> float | None:
    row = conn.execute(
        "select rate from fx_rates where on_date = ? and currency = ?", (day.isoformat(), currency)
    ).fetchone()
    return row["rate"] if row else None


# ----------------------------------------------------------------------- МосБиржа

def fetch_moex(ticker: str, first: date, last: date) -> list[tuple[str, str, float]]:
    """Дневные закрытия индекса за период: страница за страницей, пока не придёт пустая."""
    rows: list[tuple[str, str, float]] = []
    offset = 0
    while True:
        params = {
            "from": first.isoformat(),
            "till": last.isoformat(),
            "start": offset,
            "iss.meta": "off",
            "history.columns": "TRADEDATE,CLOSE",
        }
        block = json.loads(get(_moex_url().format(ticker=ticker), params))["history"]
        if not block["data"]:
            break
        for trade_date, close in block["data"]:
            if close is not None:
                rows.append((ticker, trade_date, float(close)))
        offset += len(block["data"])
    return rows


MOEX_COOLDOWN = timedelta(minutes=30)  # после неудачи не стучимся снова: отчёт не ждёт тайм-аутов


def _moex_covered(conn: sqlite3.Connection, ticker: str, day: date) -> bool:
    """В хранилище есть закрытия, нужные отчёту за `day`: на сам день и неделей раньше.

    Торгов нет в выходные, поэтому «есть» — закрытие не старше трёх дней до нужной даты.
    Проверяем по самим данным, а не по журналу загрузок: так видно и дыры в истории.
    """
    def near(d: date) -> bool:
        return conn.execute(
            "select 1 from index_history where ticker = ? and trade_date between ? and ? limit 1",
            (ticker, (d - timedelta(days=3)).isoformat(), d.isoformat()),
        ).fetchone() is not None

    return near(day) and near(day - timedelta(days=7))


def ensure_moex(conn: sqlite3.Connection, settings: Settings, day: date) -> None:
    """Догрузить закрытия индекса так, чтобы был покрыт `day`.

    Учебная история уже в прошлом, поэтому один удачный запрос забирает индекс сразу
    до конца истории (last_report_date): дальше отчёты читают его из хранилища и в сеть
    не ходят. Закрытия «после» дня в расчёт не попадают — index_close берёт дату не позже дня.
    После неудачи 30 минут сеть не трогаем: МосБиржа из учебной сети часто молчит,
    и каждый отчёт иначе ждал бы ~50 секунд тайм-аутов.
    """
    ticker = settings.moex_index
    if _moex_covered(conn, ticker, day):
        return
    failed = store.get_state(conn, "moex_failed_at")
    if failed and datetime.now(timezone.utc) - datetime.fromisoformat(failed) < MOEX_COOLDOWN:
        raise FetchError(f"недоступна (неудачная попытка в {datetime.fromisoformat(failed):%H:%M}, "
                         f"повтор через {MOEX_COOLDOWN.seconds // 60} мин)", attempts=0)
    last = max(day, min(settings.last_report_date, date.today()))
    try:
        rows = fetch_moex(ticker, day - timedelta(days=21), last)
        if not rows:
            # Код 200 ещё не значит, что данные есть: пустой ответ — тоже сбой источника.
            raise FetchError(f"МосБиржа вернула пустую историю {ticker} до {day}", attempts=1)
    except FetchError:
        with store.transaction(conn):
            store.set_state(conn, "moex_failed_at", store.now())
        raise
    with store.transaction(conn):
        conn.executemany(
            "insert into index_history (ticker, trade_date, close) values (?, ?, ?) "
            "on conflict (ticker, trade_date) do update set close = excluded.close",
            rows,
        )
        conn.execute(
            "insert into fetch_log (source, day, fetched_at) values (?, ?, ?) "
            "on conflict (source, day) do update set fetched_at = excluded.fetched_at",
            (f"moex:{ticker}", last.isoformat(), store.now()),
        )
        conn.execute("delete from state where key = 'moex_failed_at'")
    log.info("МосБиржа %s: сохранено %d торговых дней с %s по %s", ticker, len(rows), day - timedelta(days=21), last)


def index_close(conn: sqlite3.Connection, ticker: str, day: date) -> tuple[date, float] | None:
    """Последнее закрытие не позже day (в выходные торгов нет)."""
    row = conn.execute(
        "select trade_date, close from index_history where ticker = ? and trade_date <= ? "
        "and trade_date > ? order by trade_date desc limit 1",
        (ticker, day.isoformat(), (day - timedelta(days=10)).isoformat()),
    ).fetchone()
    return (date.fromisoformat(row["trade_date"]), row["close"]) if row else None


# ------------------------------------------------------------------------ сборка

def _reason(error: Exception) -> str:
    if isinstance(error, FetchError):
        return error.reason
    return f"{type(error).__name__}: {error}"


def context(conn: sqlite3.Connection, settings: Settings, day: date) -> ExternalContext:
    """Внешние показатели на анализируемый день и неделей раньше. Никогда не падает."""
    ctx = ExternalContext(enabled=settings.external_enabled)
    if not settings.external_enabled:
        ctx.errors.append("внешние источники выключены (PRIME_OFFLINE=1)")
        return ctx

    week_ago = day - timedelta(days=7)
    try:
        ensure_fx(conn, settings, day)
        ensure_fx(conn, settings, week_ago)
    except Exception as error:  # внешний источник не должен ронять основной отчёт
        log.warning("ЦБ недоступен для %s: %s", day, _reason(error))
        ctx.errors.append(f"курсы ЦБ: {_reason(error)}")
    for currency in settings.currencies:
        ctx.items.append(ExternalItem(currency, fx_rate(conn, day, currency), fx_rate(conn, week_ago, currency)))

    moex_error = None
    try:
        ensure_moex(conn, settings, day)
    except Exception as error:
        moex_error = _reason(error)
        log.warning("МосБиржа недоступна для %s: %s", day, moex_error)
    now_close = index_close(conn, settings.moex_index, day)
    prev_close = index_close(conn, settings.moex_index, week_ago)
    # Сеть подвела, но в хранилище есть свежие закрытия (не старше выходных) — показываем их без тревоги.
    fresh = now_close and prev_close and (day - now_close[0]).days <= 3 and (week_ago - prev_close[0]).days <= 3
    if moex_error and not fresh:
        ctx.errors.append(f"МосБиржа: {moex_error}")
    ctx.items.append(
        ExternalItem(
            settings.moex_index,
            now_close[1] if now_close else None,
            prev_close[1] if prev_close else None,
            note=f"закрытие {now_close[0]:%d.%m}" if now_close else "",
        )
    )
    return ctx

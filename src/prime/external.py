"""Внешний контекст: курсы Банка России и индекс МосБиржи на дату отчёта.

Зачем руководителю: отличить «упали мы» от «упал рынок». Подписка платится в рублях,
поэтому курс показывает фон для покупательной способности и расходов на зарубежных
партнёров, а индекс МосБиржи — общее настроение рынка за ту же неделю.

Правила:
* показатели берём на анализируемый день отчёта (вчера относительно даты отчёта),
  а не на сегодня: on_date — день, о котором спрашивали; дата из ответа ЦБ хранится отдельно;
* у МосБиржи в выходные торгов нет — берём последний торговый день не позже нужной даты.
  Будний день без закрытия — либо праздник, либо дыра в архиве. Отличить их можно только
  ответом API за этот день (index_checked): пока ответа нет, полнота помечается как
  неподтверждённая, а в отчёте видна фактическая дата закрытия;
* одно и то же закрытие на обеих сторонах сравнения (длинные праздники, единственная строка
  ответа) — не «рынок не изменился», а «изменение не определено»;
* всё, что уже скачано, лежит в SQLite и повторно не запрашивается;
* если источник не ответил даже после повторов, отчёт всё равно формируется,
  а в нём написано, что внешних данных нет.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
import json
import re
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
    as_of: date | None = None
    is_index: bool = False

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
    live: bool = False

    @property
    def ok(self) -> bool:
        return self.enabled and not self.errors and all(i.value is not None for i in self.items)


# --------------------------------------------------------------------------- ЦБ

def parse_cbr(content: bytes, on_date: date, currencies: tuple[str, ...]) -> list[tuple[str, str, str, float]]:
    """Разобрать XML ЦБ: (on_date, currency, cbr_date, рублей за 1 единицу)."""
    try:
        root = ET.fromstring(content)  # байты: кодировку windows-1251 парсер прочтёт сам
        cbr_date = datetime.strptime(root.get("Date", ""), "%d.%m.%Y").date()
    except (ET.ParseError, ValueError, TypeError) as error:
        raise FetchError(f"ответ ЦБ не разобран: {error}", attempts=1) from None
    if cbr_date > on_date:
        raise FetchError("ЦБ вернул курс за будущую дату", attempts=1)
    rows = []
    for valute in root.iter("Valute"):
        code = valute.findtext("CharCode")
        if code not in currencies:
            continue
        try:
            vunit = valute.findtext("VunitRate")
            value, nominal = valute.findtext("Value"), valute.findtext("Nominal")
            # Как в ДЗ-4: курс за единицу = Value / Nominal; VunitRate, если есть, должен с ним совпасть.
            per_unit = float(value.replace(",", ".")) / int(nominal) if value and nominal else None
            rate = float(vunit.replace(",", ".")) if vunit else per_unit
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            raise FetchError(f"ЦБ вернул нечитаемый курс {code}", attempts=1) from None
        if rate is None:
            raise FetchError(f"ЦБ вернул нечитаемый курс {code}", attempts=1)
        if per_unit is not None and abs(rate - per_unit) > 1e-4 * max(per_unit, 1e-9):
            raise FetchError(f"ЦБ: VunitRate {code} не равен Value/Nominal", attempts=1)
        if not math.isfinite(rate) or rate <= 0:
            raise FetchError("ЦБ вернул недопустимый курс", attempts=1)
        rows.append((on_date.isoformat(), code, cbr_date.isoformat(), rate))
    missing = set(currencies) - {r[1] for r in rows}
    if missing:
        raise FetchError(f"в ответе ЦБ нет валют {sorted(missing)}", attempts=1)
    return rows


def ensure_fx(conn: sqlite3.Connection, settings: Settings, day: date, *, live: bool = False) -> None:
    # Сравниваем множества валют, а не число строк: USD+EUR в кэше не заменяют USD+CNY в конфигурации.
    have = {r[0] for r in conn.execute("select currency from fx_rates where on_date = ?", (day.isoformat(),))}
    if not live and set(settings.currencies) <= have:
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
    url = _moex_url().format(ticker=ticker)
    proxy = os.environ.get("MOEX_PROXY", "").strip() or None
    if proxy and url == MOEX_URL.replace("https:", "http:").format(ticker=ticker):
        url = MOEX_URL.format(ticker=ticker)
    if proxy:
        match = re.fullmatch(r"http://127[.]0[.]0[.]1:([0-9]{1,5})", proxy)
        if not match or not 1 <= int(match[1]) <= 65535:
            raise FetchError("MOEX_PROXY должен иметь вид http://127.0.0.1:порт", 0)
        if not url.startswith("https://iss.moex.com/"):
            raise FetchError("Прокси доступен только для HTTPS API iss.moex.com", 0)
    offset = 0
    while True:
        params = {
            "from": first.isoformat(),
            "till": last.isoformat(),
            "start": offset,
            "iss.meta": "off",
            "history.columns": "TRADEDATE,CLOSE",
        }
        try:
            block = json.loads(get(url, params, proxy=proxy))["history"]
            if not isinstance(block["data"], list):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise FetchError("Неожиданный формат истории Мосбиржи", 1) from None
        if not block["data"]:
            break
        if offset + len(block["data"]) > (last - first).days + 1:
            raise FetchError("Повтор страниц в истории Мосбиржи", 1)
        try:
            for trade_date, close in block["data"]:
                if not first <= date.fromisoformat(trade_date) <= last:
                    raise ValueError
                if close is not None:
                    price = float(close)
                    if not math.isfinite(price) or price <= 0 or (rows and trade_date <= rows[-1][1]):
                        raise ValueError
                    rows.append((ticker, trade_date, price))
        except (ValueError, TypeError):
            raise FetchError("Некорректная дата или цена в истории Мосбиржи", 1) from None
        offset += len(block["data"])
    return rows


def import_moex(conn: sqlite3.Connection, settings: Settings, path: Path) -> int:
    """Разовая загрузка архива IMOEX в локальный кэш без сети.

    Архив не подтверждает, что будний день без закрытия был праздником: такие дни остаются
    «неподтверждёнными» (см. weekday_gaps), пока их не покроет ответ API.
    """
    ticker = settings.moex_index
    first = settings.first_day - timedelta(days=7)
    last = settings.last_report_date - timedelta(days=1)
    rows = []
    previous = None
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file)
        if next(reader, None) != ["SECID", "TRADEDATE", "CLOSE"]:
            raise ValueError("Ожидаются столбцы SECID,TRADEDATE,CLOSE")
        for code, raw_day, raw_price in reader:
            day, price = date.fromisoformat(raw_day), float(raw_price)
            if code != ticker or not math.isfinite(price) or price <= 0 or day > last:
                raise ValueError(f"Недопустимая строка {reader.line_num} архива индекса")
            if previous and not 1 <= (day - previous).days <= 10:
                raise ValueError(f"Нарушена последовательность дат у {raw_day}")
            rows.append((ticker, day.isoformat(), price))
            previous = day
    if not rows or rows[0][1] > first.isoformat() or (last - previous).days > 3:
        raise ValueError("Архив не покрывает границы учебной истории")
    with store.transaction(conn):
        conn.executemany(
            "insert into index_history(ticker, trade_date, close) values (?, ?, ?) "
            "on conflict(ticker, trade_date) do update set close=excluded.close", rows)
        store.set_state(conn, f"archive:{ticker}", f"{first}:{last}:{len(rows)}")
        conn.execute("delete from state where key='moex_failed_at'")
    return len(rows)


MOEX_COOLDOWN = timedelta(minutes=30)  # после неудачи не стучимся снова: отчёт не ждёт тайм-аутов


def index_close(conn: sqlite3.Connection, ticker: str, day: date) -> tuple[date, float] | None:
    """Последнее закрытие не позже day (в выходные торгов нет)."""
    row = conn.execute(
        "select trade_date, close from index_history where ticker = ? and trade_date <= ? "
        "and trade_date > ? order by trade_date desc limit 1",
        (ticker, day.isoformat(), (day - timedelta(days=10)).isoformat()),
    ).fetchone()
    return (date.fromisoformat(row["trade_date"]), row["close"]) if row else None


def weekday_gaps(conn: sqlite3.Connection, ticker: str, first: date, last: date) -> list[date]:
    """Будни из [first, last] без закрытия, про которые API ещё не подтвердил отсутствие торгов.

    Это либо праздники, либо дыры архива — без ответа API их не различить. Выходные не считаем:
    торгов по субботам и воскресеньям в учебной истории не бывает, а если они были, закрытие есть в данных.
    """
    have = {r[0] for r in conn.execute(
        "select trade_date from index_history where ticker = ? and trade_date between ? and ?",
        (ticker, first.isoformat(), last.isoformat()))}
    checked = {r[0] for r in conn.execute(
        "select day from index_checked where ticker = ? and day between ? and ?",
        (ticker, first.isoformat(), last.isoformat()))}
    return [d for d in source_calendar(first, last)
            if d.weekday() < 5 and d.isoformat() not in have and d.isoformat() not in checked]


def source_calendar(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def _unconfirmed(conn: sqlite3.Connection, ticker: str, day: date) -> tuple[tuple[date, float] | None, list[date]]:
    """Закрытие для day и будни между ним и day, отсутствие торгов в которые не подтверждено."""
    close = index_close(conn, ticker, day)
    since = close[0] + timedelta(days=1) if close else day - timedelta(days=9)
    return close, weekday_gaps(conn, ticker, since, day)


def _save_moex(conn: sqlite3.Connection, ticker: str, rows, first: date, last: date) -> None:
    """Закрытия из ответа API и отметка: за дни [first, last] API ответил, торгов нет там, где нет строк."""
    checked_to = min(last, datetime.now(timezone.utc).date() - timedelta(days=1))
    with store.transaction(conn):
        conn.executemany(
            "insert into index_history (ticker, trade_date, close) values (?, ?, ?) "
            "on conflict (ticker, trade_date) do update set close = excluded.close",
            rows,
        )
        conn.executemany("insert or ignore into index_checked (ticker, day) values (?, ?)",
                         [(ticker, d.isoformat()) for d in source_calendar(first, checked_to)])
        conn.execute(
            "insert into fetch_log (source, day, fetched_at) values (?, ?, ?) "
            "on conflict (source, day) do update set fetched_at = excluded.fetched_at",
            (f"moex:{ticker}", last.isoformat(), store.now()),
        )
        conn.execute("delete from state where key = 'moex_failed_at'")


def ensure_moex(conn: sqlite3.Connection, settings: Settings, day: date, *, live: bool = False):
    """Догрузить закрытия индекса так, чтобы для `day` и `day − 7` полнота была подтверждена.

    Подтверждена — это закрытие ровно на нужный день или все будни между закрытием и днём
    покрыты ответом API (праздник). Архив и прошлые ответы читаются из SQLite; в сеть идём,
    только если подтверждения нет. Учебная история в прошлом, поэтому один удачный запрос
    забирает индекс сразу до конца истории. Закрытия «после» дня в расчёт не попадают:
    index_close берёт дату не позже дня.
    После неудачи 30 минут сеть не трогаем: каждый отчёт иначе ждал бы тайм-аутов.
    """
    ticker = settings.moex_index
    if not live and not any(_unconfirmed(conn, ticker, d)[1] or not index_close(conn, ticker, d)
                            for d in (day, day - timedelta(days=7))):
        return
    failed = store.get_state(conn, "moex_failed_at")
    if not live and failed and datetime.now(timezone.utc) - datetime.fromisoformat(failed) < MOEX_COOLDOWN:
        raise FetchError(f"недоступна (неудачная попытка в {datetime.fromisoformat(failed):%H:%M}, "
                         f"повтор через {MOEX_COOLDOWN.seconds // 60} мин)", attempts=0)
    first = day - timedelta(days=21)
    last = day if live else max(day, min(settings.last_report_date, date.today()))
    try:
        from prime.route import local_route
        with local_route(settings.root):
            rows = fetch_moex(ticker, first, last)
        if live:
            # При живой проверке берём обе цены непосредственно из ответа сервера.
            def close_at(d):
                return next(((date.fromisoformat(dt), price) for _, dt, price in reversed(rows)
                             if (d - timedelta(days=10)).isoformat() < dt <= d.isoformat()), None)
            current, previous = close_at(day), close_at(day - timedelta(days=7))
            if not current or not previous:
                raise FetchError("Неполный ответ Мосбиржи за запрошенные даты", 1)
        if not rows:
            # Код 200 ещё не значит, что данные есть: пустой ответ — тоже сбой источника.
            raise FetchError(f"МосБиржа вернула пустую историю {ticker} до {day}", attempts=1)
    except FetchError:
        if live:
            raise
        with store.transaction(conn):
            store.set_state(conn, "moex_failed_at", store.now())
        raise
    _save_moex(conn, ticker, rows, first, last)
    log.info("МосБиржа %s: сохранено %d торговых дней с %s по %s", ticker, len(rows), first, last)
    if live:
        return current, previous


# ------------------------------------------------------------------------ сборка

def _reason(error: Exception) -> str:
    if isinstance(error, FetchError):
        return error.reason
    return f"{type(error).__name__}: {error}"


def context(conn: sqlite3.Connection, settings: Settings, day: date, *, live: bool = False) -> ExternalContext:
    """Внешние показатели на анализируемый день и неделей раньше. Никогда не падает."""
    ctx = ExternalContext(enabled=settings.external_enabled, live=live)
    if not settings.external_enabled:
        ctx.errors.append("внешние источники выключены (PRIME_OFFLINE=1)")
        return ctx

    week_ago = day - timedelta(days=7)
    fx_status = []
    for target in (day, week_ago):
        source = "API" if live else "SQLite/API"
        try:
            ensure_fx(conn, settings, target, live=live)
        except Exception as error:
            source = "резерв SQLite"
            log.warning("ЦБ недоступен для %s: %s", target, _reason(error))
            ctx.errors.append(f"ЦБ {target}: {_reason(error)}")
            if not live:
                break
        fx_status.append(source)
    for currency in settings.currencies:
        note = ""
        if live:
            labels = []
            for target, label in zip((day, week_ago), fx_status):
                row = conn.execute("select cbr_date from fx_rates where on_date=? and currency=?",
                                   (target.isoformat(), currency)).fetchone()
                labels.append(f"{label} {row[0]}" if row else "нет данных")
            note = " / ".join(labels)
        current = conn.execute("select rate, cbr_date from fx_rates where on_date=? and currency=?",
                               (day.isoformat(), currency)).fetchone()
        ctx.items.append(ExternalItem(currency, current[0] if current else None,
                                      fx_rate(conn, week_ago, currency), note,
                                      as_of=date.fromisoformat(current[1]) if current else None))
    missing = [i.item for i in ctx.items if i.value is None or i.prev_value is None]
    if missing and not any(e.startswith("ЦБ") for e in ctx.errors):
        ctx.errors.append(f"ЦБ: нет курса {', '.join(missing)} на {day} или {week_ago}")

    ticker = settings.moex_index
    pair = None
    try:
        pair = ensure_moex(conn, settings, day, live=live)
    except Exception as error:
        log.warning("МосБиржа недоступна для %s: %s", day, _reason(error))
        ctx.errors.append(f"МосБиржа: {_reason(error)}")
    now_close, prev_close = pair or (index_close(conn, ticker, day), index_close(conn, ticker, week_ago))
    if not now_close or not prev_close:
        if not any(msg.startswith("МосБиржа:") for msg in ctx.errors):
            ctx.errors.append("МосБиржа: нет закрытий для сравнения за неделю")
    gaps = [] if pair else sorted(set(_unconfirmed(conn, ticker, day)[1] + _unconfirmed(conn, ticker, week_ago)[1]))
    if gaps and (now_close or prev_close):
        ctx.errors.append(f"МосБиржа: нет закрытия за будни {', '.join(f'{d:%d.%m}' for d in gaps)} — "
                          "праздник или пропуск архива не подтверждены")
    note = f"закрытие {now_close[0]:%d.%m}" if now_close else ""
    if now_close and any(now_close[0] < d <= day for d in gaps):
        note += f"; нет закрытия за {', '.join(f'{d:%d.%m}' for d in gaps if now_close[0] < d <= day)}"
    if live:
        label = "API" if pair else "резерв SQLite"
        note = " / ".join(f"{label} {x[0]}" if x else "нет данных" for x in (now_close, prev_close))
    if now_close and prev_close and now_close[0] == prev_close[0]:
        # Одно наблюдение на обеих сторонах: изменение не 0 %, а неизвестно.
        ctx.errors.append(f"МосБиржа: одно и то же закрытие {now_close[0]:%d.%m} на обеих датах — "
                          "изменение за неделю не определено")
        prev_close = None
    ctx.items.append(ExternalItem(ticker, now_close[1] if now_close else None,
                                 prev_close[1] if prev_close else None, note,
                                 as_of=now_close[0] if now_close else None, is_index=True))
    return ctx

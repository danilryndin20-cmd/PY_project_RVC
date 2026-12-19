"""Регрессионные тесты аудита: по одному или несколько на каждый подтверждённый дефект.

Имена тестов начинаются с кода находки из отчёта аудита (D — раздел V.3, E — найдено при аудите).
Сеть и Telegram подменены, PostgreSQL не нужна: см. conftest.make_store.
"""

from __future__ import annotations

import json
import random
import sqlite3
import time
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pandas as pd
import pytest
import requests

from conftest import spike_22_23_aug, synthetic_frames
from prime import bot, checks, cli, external, pipeline, report, source, store, telegram
from prime.source import Loader
from prime.window import daily_metrics

REAL_SLEEP = time.sleep  # фикстура ниже глушит time.sleep глобально; Streamlit AppTest без неё крутится вхолостую


@pytest.fixture(autouse=True)
def no_network_no_sleep(monkeypatch):
    from contextlib import nullcontext
    from prime import fetch, route
    monkeypatch.setattr(route, "local_route", lambda root: nullcontext())
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    monkeypatch.delenv("MOEX_PROXY", raising=False)
    monkeypatch.delenv("PRIME_RUN_SOURCE", raising=False)


def run_args(**kw):
    base = dict(no_send=False, no_external=True, live=False, print_=False, crash=False, run_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def tg_response(status: int, body: dict | None = None, json_ok: bool = True):
    response = Mock(ok=200 <= status < 300, status_code=status,
                    headers={"content-type": "application/json"} if json_ok else {})
    if json_ok:
        response.json.return_value = body if body is not None else {"ok": status == 200, "result": {}}
    else:
        response.json.side_effect = ValueError("not json")
    return response


# ---------------------------------------------------------------- D1: успех дня и файл отчёта

def test_d1_file_failure_after_commit_is_recovered_without_skipping(make_store, monkeypatch):
    conn, s = make_store(replay_start=date(2026, 6, 10))
    good_write = pipeline.write_local
    monkeypatch.setattr(pipeline, "write_local", Mock(side_effect=OSError("disk full")))
    code = cli.cmd_replay(conn, s, Loader(conn, s), run_args(no_send=True))
    assert code == cli.EXIT_PARTIAL                   # явный сигнал, а не падение посередине
    assert store.last_done(conn) == date(2026, 6, 10)  # момент успеха — фиксация SQLite
    assert not (s.reports_dir / "2026-06-10.md").exists()

    monkeypatch.setattr(pipeline, "write_local", good_write)
    assert cli.cmd_replay(conn, s, Loader(conn, s), run_args(no_send=True)) == 0
    assert store.last_done(conn) == date(2026, 6, 11)
    restored = (s.reports_dir / "2026-06-10.md").read_text(encoding="utf-8")
    saved = conn.execute("select markdown from reports where report_date='2026-06-10'").fetchone()[0]
    assert restored == saved and restored.startswith("# Отчёт ПРАЙМ на 10.06.2026")


def test_d1_failure_before_commit_writes_nothing(make_store):
    conn, s = make_store(replay_start=date(2026, 6, 10))
    with pytest.raises(RuntimeError):
        cli.cmd_replay(conn, s, Loader(conn, s), run_args(no_send=True, crash=True))
    assert store.last_done(conn) is None
    assert not (s.reports_dir / "2026-06-10.md").exists()
    assert conn.execute("select count(*) from reports").fetchone()[0] == 0


def test_d1_file_is_never_partial(make_store, monkeypatch):
    import os
    conn, s = make_store()
    result = pipeline.compute(conn, s, Loader(conn, s), date(2026, 6, 10), use_external=False, alert_charts=False)
    path = pipeline.write_local(s, result)
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("interrupted")))
    result.markdown = "изменённый текст"
    with pytest.raises(OSError):
        pipeline.write_local(s, result)
    assert path.read_text(encoding="utf-8") == before          # старый файл цел
    assert not list(path.parent.glob("*.tmp"))                 # временный файл убран


def test_d1_delivery_happens_once_even_if_file_fails(make_store, monkeypatch):
    conn, s = make_store(replay_start=date(2026, 6, 10))
    s = replace(s, telegram_token="dummy", telegram_chat_id="1")
    post = Mock(return_value=tg_response(200))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(pipeline, "write_local", Mock(side_effect=OSError("disk full")))
    assert cli.cmd_replay(conn, s, Loader(conn, s), run_args()) == cli.EXIT_PARTIAL
    sent_texts = [c.kwargs["data"].get("text", "") for c in post.call_args_list]
    assert sum("отчёт на 10.06.2026" in t for t in sent_texts) == 1
    assert conn.execute("select status from outbox where key='summary:2026-06-10'").fetchone()[0] == "sent"


# ---------------------------------------------------------------- D2 и E7: постоянный отказ доставки

def test_d2_permanent_403_is_signalled_and_does_not_block_queue_forever(make_store, monkeypatch):
    conn, s = make_store(replay_start=date(2026, 6, 10))
    s = replace(s, telegram_token="dummy", telegram_chat_id="1")
    post = Mock(return_value=tg_response(403, {"ok": False, "description": "Forbidden: bot was blocked by the user"}))
    monkeypatch.setattr(requests, "post", post)
    codes = [cli.cmd_replay(conn, s, Loader(conn, s), run_args()) for _ in range(4)]
    assert codes == [cli.EXIT_PARTIAL] * 4                      # расчёт сделан, доставка — нет
    assert store.last_done(conn) == date(2026, 6, 13)
    status = dict(conn.execute("select key, status from outbox").fetchall())
    assert status["summary:2026-06-10"] == "failed"             # после MAX_ATTEMPTS — не блокирует очередь
    tried = [c.kwargs["data"]["text"][:40] for c in post.call_args_list]
    assert len(tried) == 4 and "10.06.2026" in tried[0] and "11.06.2026" in tried[3]
    assert conn.execute("select attempts from outbox where key='summary:2026-06-11'").fetchone()[0] == 1


def test_e7_bad_request_fails_one_message_and_others_go(make_store, monkeypatch):
    conn, s = make_store()
    s = replace(s, telegram_token="dummy", telegram_chat_id="1")
    for key, d in (("summary:a", "2026-06-10"), ("summary:b", "2026-06-11")):
        conn.execute("insert into outbox (key, report_date, kind, text, status, created_at) "
                     "values (?, ?, 'summary', ?, 'pending', 'x')", (key, d, key))
    post = Mock(side_effect=[tg_response(400, {"ok": False, "description": "Bad Request: message is too long"}),
                             tg_response(200)])
    monkeypatch.setattr(requests, "post", post)
    assert pipeline.deliver(conn, s) == (1, 1)
    assert dict(conn.execute("select key, status from outbox").fetchall()) == {"summary:a": "failed", "summary:b": "sent"}
    assert cli.cmd_resolve(conn, s, None, SimpleNamespace(key="summary:a", decision="retry")) == 0
    assert conn.execute("select status, attempts from outbox where key='summary:a'").fetchone()[:] == ("pending", 0)


# ---------------------------------------------------------------- D3: повторы отправки

def test_d3_ambiguous_5xx_is_not_resent(monkeypatch):
    post = Mock(return_value=tg_response(502, json_ok=False))
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(telegram.DeliveryUnknown):
        telegram.send_message("dummy", "1", "текст")
    assert post.call_count == 1


def test_d3_safe_cases_are_retried(monkeypatch):
    post = Mock(side_effect=[tg_response(429, {"ok": False, "parameters": {"retry_after": 1}}), tg_response(200)])
    monkeypatch.setattr(requests, "post", post)
    telegram.send_message("dummy", "1", "текст")
    assert post.call_count == 2                                  # 429: Telegram явно не принял запрос
    post = Mock(side_effect=[requests.ConnectTimeout(), tg_response(200)])
    monkeypatch.setattr(requests, "post", post)
    telegram.send_message("dummy", "1", "текст")
    assert post.call_count == 2                                  # соединение не установлено — запроса не было
    post = Mock(side_effect=requests.ReadTimeout())
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(telegram.DeliveryUnknown):
        telegram.send_message("dummy", "1", "текст")
    assert post.call_count == 1                                  # ответ потерян — не повторяем
    post = Mock(return_value=tg_response(429, json_ok=False))
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(telegram.TelegramError):                  # 429 без JSON не роняет разбор
        telegram.send_message("dummy", "1", "текст")


def test_d3_reads_are_retried_and_bad_json_is_an_error(monkeypatch):
    post = Mock(side_effect=[tg_response(502, json_ok=False), tg_response(503, json_ok=False),
                             tg_response(200, {"ok": True, "result": []})])
    monkeypatch.setattr(requests, "post", post)
    assert telegram.chat_ids("dummy") == []
    assert post.call_count == 3                                  # чтение повторять безопасно
    monkeypatch.setattr(requests, "post", Mock(return_value=tg_response(200, json_ok=False)))
    with pytest.raises(telegram.TelegramError):
        telegram.chat_ids("dummy")


# ---------------------------------------------------------------- D4: статус по истории, а не по очереди

def summary_text(conn, d: date) -> str:
    return conn.execute("select text from reports where report_date=?", (d.isoformat(),)).fetchone()[0]


def test_d4_summary_does_not_depend_on_future_delivery(make_store, monkeypatch):
    direct, s1 = make_store(tweak=spike_22_23_aug, folder="direct")
    cli._run_day(direct, s1, Loader(direct, s1), date(2026, 8, 23), "report", run_args(no_send=True))

    reverse, s2 = make_store(tweak=spike_22_23_aug, folder="reverse")
    s2 = replace(s2, telegram_token="dummy", telegram_chat_id="1")
    monkeypatch.setattr(requests, "post", Mock(return_value=tg_response(200)))
    cli._run_day(reverse, s2, Loader(reverse, s2), date(2026, 8, 24), "report", run_args())
    cli._run_day(reverse, s2, Loader(reverse, s2), date(2026, 8, 23), "report", run_args(no_send=True))

    assert summary_text(reverse, date(2026, 8, 23)) == summary_text(direct, date(2026, 8, 23))
    assert "🚨 Тревога: рост отмен подписок" in summary_text(direct, date(2026, 8, 23))
    assert "Продолжается: рост отмен подписок (с сб 22.08)" in summary_text(reverse, date(2026, 8, 24))


def test_d4_same_texts_in_forward_reverse_and_random_order(make_store):
    dates = source.calendar(date(2026, 8, 20), date(2026, 8, 28))
    orders = {"forward": dates, "reverse": dates[::-1], "random": random.Random(7).sample(dates, len(dates))}
    texts = {}
    for name, order in orders.items():
        conn, s = make_store(tweak=spike_22_23_aug, folder=name)
        for d in order:
            cli._run_day(conn, s, Loader(conn, s), d, "backfill", run_args())
        texts[name] = [summary_text(conn, d) for d in dates]
    assert texts["forward"] == texts["reverse"] == texts["random"]


# ---------------------------------------------------------------- D8: бот не обещает лишнего

def test_d8_bot_reply_contains_alert_details(make_store):
    conn, s = make_store(tweak=spike_22_23_aug)
    s = replace(s, telegram_token="dummy", telegram_chat_id="1")
    fresh = bot.answer(conn, s, Loader(conn, s), "/report 2026-08-23")
    assert "следующем сообщении" not in fresh
    assert "Рост отмен подписок" in fresh and "Обычно ~" in fresh
    assert not conn.execute("select count(*) from outbox").fetchone()[0]

    cli._run_day(conn, s, Loader(conn, s), date(2026, 8, 23), "report", run_args(no_send=True))
    cached = bot.answer(conn, s, Loader(conn, s), "/report 2026-08-23")
    assert cached.startswith("Сохранённая сводка") and "Обычно ~" in cached
    assert not conn.execute("select count(*) from outbox").fetchone()[0]


def test_d8_legacy_cached_text_loses_the_promise(make_store):
    conn, s = make_store()
    conn.execute("insert into reports (report_date, day, mode, reliable, text, created_at) values "
                 "('2026-06-10', '2026-06-09', 'report', 1, "
                 "'🚨 Тревога: рост отмен подписок — подробности в следующем сообщении', 'x')")
    assert "следующем сообщении" not in bot.answer(conn, s, None, "/report 2026-06-10")


# ---------------------------------------------------------------- D5, D6: Мосбиржа

def trading_closes(skip=()) -> dict[date, float]:
    d, out, price = date(2024, 12, 16), {}, 2500.0
    while d <= date(2026, 8, 28):
        if d.weekday() < 5 and d not in skip:
            out[d] = round(price, 2)
        price += 0.37
        d += timedelta(days=1)
    return out


def iss(closes: dict[date, float], calls: list):
    def get(url, params, **kwargs):
        calls.append(params)
        if "date_req" in params:
            raise AssertionError("ЦБ в этом тесте не нужен")
        lo, hi = date.fromisoformat(params["from"]), date.fromisoformat(params["till"])
        rows = [[d.isoformat(), c] for d, c in sorted(closes.items()) if lo <= d <= hi]
        page = rows[params["start"]:params["start"] + 100]
        return json.dumps({"history": {"data": page}}).encode()
    return get


def import_archive(tmp_path, conn, settings, closes):
    path = tmp_path / "IMOEX.csv"
    path.write_text("SECID,TRADEDATE,CLOSE\n" + "".join(f"IMOEX,{d},{c}\n" for d, c in sorted(closes.items())),
                    encoding="utf-8")
    return external.import_moex(conn, settings, path)


def market_settings():
    from prime.config import load_settings
    return replace(load_settings(), external_enabled=True, currencies=())


def test_d5_archive_hole_is_not_silently_filled(tmp_path, monkeypatch):
    s = market_settings()
    full, holed = trading_closes(), trading_closes(skip={date(2026, 6, 9)})
    day = date(2026, 6, 9)

    offline = store.connect(tmp_path / "offline.sqlite")
    import_archive(tmp_path, offline, s, holed)
    monkeypatch.setattr(external, "get", Mock(side_effect=external.FetchError("нет сети", 3)))
    ctx = external.context(offline, s, day)
    imoex = ctx.items[-1]
    assert imoex.value == holed[date(2026, 6, 8)]                 # фактическое значение — 08.06…
    assert "08.06" in imoex.note and "09.06" in imoex.note      # …с фактической датой и пропуском
    assert not ctx.ok and any("09.06" in e for e in ctx.errors)  # полнота не выдаётся за подтверждённую

    online = store.connect(tmp_path / "online.sqlite")
    import_archive(tmp_path, online, s, holed)
    calls = []
    monkeypatch.setattr(external, "get", iss(full, calls))
    ctx = external.context(online, s, day)
    assert ctx.ok and ctx.items[-1].value == full[day]          # дыра архива дозагружена из API
    assert calls


def test_d5_holiday_confirmed_by_api_is_not_a_hole(tmp_path, monkeypatch):
    s = market_settings()
    holiday = date(2026, 6, 12)                                  # пятница, торгов нет
    closes = trading_closes(skip={holiday})
    conn = store.connect(tmp_path / "x.sqlite")
    import_archive(tmp_path, conn, s, closes)
    calls = []
    monkeypatch.setattr(external, "get", iss(closes, calls))
    ctx = external.context(conn, s, date(2026, 6, 13))
    assert ctx.ok and ctx.items[-1].value == closes[date(2026, 6, 11)]
    assert "закрытие 11.06" in ctx.items[-1].note
    n = len(calls)
    external.context(conn, s, date(2026, 6, 13))
    assert len(calls) == n                                       # подтверждение сохранено, сеть не нужна


def test_d5_import_reports_weekday_gaps_without_hardcoded_counts(tmp_path):
    s = market_settings()
    conn = store.connect(tmp_path / "x.sqlite")
    n = import_archive(tmp_path, conn, s, trading_closes(skip={date(2026, 6, 9)}))
    gaps = external.weekday_gaps(conn, s.moex_index, s.first_day - timedelta(days=7), s.last_report_date)
    assert n == len(trading_closes()) - 1 and date(2026, 6, 9) in gaps


def test_d6_single_close_is_not_a_zero_market_change(tmp_path, monkeypatch):
    s = replace(market_settings(), currencies=("USD",))

    def get(url, params, **kwargs):
        if "date_req" in params:
            stamp = params["date_req"].replace("/", ".")
            return (f'<ValCurs Date="{stamp}"><Valute><CharCode>USD</CharCode><VunitRate>80</VunitRate>'
                    '</Valute></ValCurs>').encode()
        return b'{"history":{"data":[]}}' if params["start"] else b'{"history":{"data":[["2026-06-02",2500.0]]}}'

    monkeypatch.setattr(external, "get", get)
    conn = store.connect(tmp_path / "x.sqlite")
    ctx = external.context(conn, s, date(2026, 6, 9), live=True)
    imoex = ctx.items[-1]
    assert imoex.change is None and not ctx.ok
    assert any("02.06" in e for e in ctx.errors)


def test_d6_long_holiday_gives_no_fake_change(tmp_path, monkeypatch):
    s = market_settings()
    closes = {d: c for d, c in trading_closes().items() if not date(2025, 12, 31) <= d <= date(2026, 1, 8)}
    conn = store.connect(tmp_path / "x.sqlite")
    import_archive(tmp_path, conn, s, closes)
    monkeypatch.setattr(external, "get", iss(closes, []))
    ctx = external.context(conn, s, date(2026, 1, 8))           # оба дня — внутри каникул
    assert ctx.items[-1].change is None and any("30.12" in e for e in ctx.errors)


# ---------------------------------------------------------------- D7, E2: курсы ЦБ

def cbr(codes: dict[str, str], calls: list):
    def get(url, params, **kwargs):
        calls.append(params)
        stamp = params["date_req"].replace("/", ".")
        body = "".join(f"<Valute><CharCode>{c}</CharCode><VunitRate>{v}</VunitRate></Valute>" for c, v in codes.items())
        return f'<ValCurs Date="{stamp}">{body}</ValCurs>'.encode()
    return get


def test_d7_currency_set_not_row_count(tmp_path, monkeypatch):
    from prime.config import load_settings
    s = replace(load_settings(), currencies=("USD", "CNY"))
    conn = store.connect(tmp_path / "x.sqlite")
    day = date(2026, 6, 9)
    for currency in ("USD", "EUR"):
        conn.execute("insert into fx_rates values (?, ?, ?, ?)", (day.isoformat(), currency, day.isoformat(), 90.0))
    calls = []
    monkeypatch.setattr(external, "get", cbr({"USD": "80", "CNY": "11,1"}, calls))
    external.ensure_fx(conn, s, day)
    assert len(calls) == 1 and external.fx_rate(conn, day, "CNY") == pytest.approx(11.1)


@pytest.mark.parametrize("codes", [{"USD": "80"}, {"USD": "80", "CNY": "abc"}, {"USD": "80", "CNY": "-1"}])
def test_d7_incomplete_or_invalid_answer_is_an_error(tmp_path, monkeypatch, codes):
    from prime.config import load_settings
    s = replace(load_settings(), currencies=("USD", "CNY"))
    conn = store.connect(tmp_path / "x.sqlite")
    monkeypatch.setattr(external, "get", cbr(codes, []))
    with pytest.raises(external.FetchError):
        external.ensure_fx(conn, s, date(2026, 6, 9))
    assert conn.execute("select count(*) from fx_rates").fetchone()[0] == 0


def test_e2_missing_currency_is_reported_in_summary(make_store, monkeypatch):
    conn, s = make_store()
    s = replace(s, external_enabled=True, currencies=("USD", "CNY"))
    day = date(2026, 6, 9)
    for d in (day, day - timedelta(days=7)):
        conn.execute("insert into fx_rates values (?, 'USD', ?, 80)", (d.isoformat(), d.isoformat()))
        conn.execute("insert into fx_rates values (?, 'EUR', ?, 90)", (d.isoformat(), d.isoformat()))
        conn.execute("insert into index_history values ('IMOEX', ?, 2500)", (d.isoformat(),))
    monkeypatch.setattr(external, "get", Mock(side_effect=external.FetchError("нет сети", 3)))
    ctx = external.context(conn, s, day)
    assert any(e.startswith("ЦБ") for e in ctx.errors) and not ctx.ok
    result = pipeline.compute(conn, s, Loader(conn, s), day + timedelta(days=1), alert_charts=False)
    assert "Внешние данные" in result.summary
    # Даже если кэш по ошибке сочтён полным, пропавшая валюта называется явно.
    monkeypatch.setattr(external, "ensure_fx", lambda *a, **k: None)
    ctx = external.context(conn, s, day)
    assert any("CNY" in e for e in ctx.errors) and not ctx.ok


# ---------------------------------------------------------------- E1: отток по календарю

def test_e1_churn_uses_previous_calendar_day():
    days = [date(2026, 3, 1), date(2026, 3, 2), date(2026, 8, 1), date(2026, 8, 2)]
    facts = pd.DataFrame({"revenue_kop": 1, "payments_ok": 1, "payments_failed": 0, "payments_total": 1,
                          "subs_started": 0, "subs_ended": [10, 10, 500, 10],
                          "active_end": [100_000, 99_990, 50_000, 49_990],
                          "ends_invalid": 0, **{f"ends_age{k}": 0 for k in range(7)}}, index=days)
    churn = daily_metrics(facts)["churn"]
    assert pd.isna(churn[date(2026, 8, 1)])                      # 31.07 нет — знаменателя нет
    assert churn[date(2026, 8, 2)] == pytest.approx(10 / 50_000)


# ---------------------------------------------------------------- E3: независимые итоги подписок

def test_e3_subscription_totals_do_not_come_from_channel_sums(monkeypatch):
    from prime.config import load_settings
    day = date(2026, 6, 9)
    frames = {
        source.Q_PAYMENTS: pd.DataFrame([dict(day=day, payments_total=10, payments_ok=9, payments_failed=1,
                                              payments_refunded=0, revenue_kop=900, bad_amount=0, bad_status=0)]),
        source.Q_PAY_CHANNEL: pd.DataFrame([dict(day=day, channel="organic", payments_ok=9, revenue_kop=900)]),
        # Дубль клиента в clients размножил строки соединения: по каналам 12 оформлений вместо 10.
        source.Q_STARTS: pd.DataFrame([dict(day=day, channel="organic", subs_started=12)]),
        source.Q_ENDS: pd.DataFrame([dict(day=day, channel="organic", subs_ended=3)]),
        source.Q_ACTIVE_BASE: pd.DataFrame([dict(channel="organic", active=101)]),
        source.Q_STARTS_TOTAL: pd.DataFrame([dict(day=day, subs_started=10)]),
        source.Q_ENDS_TOTAL: pd.DataFrame([dict(day=day, subs_ended=3, ends_invalid=0,
                                                **{f"ends_age{k}": 0 for k in range(7)})]),
        source.Q_ACTIVE_TOTAL: pd.DataFrame([dict(active=100)]),
    }
    empty = {source.Q_ORPHANS: ["day", "orphan_payments"], source.Q_DUPLICATES: ["day", "dup_charges"],
             source.Q_TRANSACTIONS: ["day", "tx_count", "unknown_mcc", "null_mcc", "tx_ok_kop"],
             source.Q_USAGE: ["day", "usage_count", "usage_bad"], source.Q_TICKETS: ["day", "tickets"]}
    monkeypatch.setattr(source, "_frame", lambda conn, sql, schema, params:
                        frames[sql] if sql in frames else pd.DataFrame(columns=empty[sql]))
    engine = MagicMock()
    daily, channels = source.load_range(engine, load_settings(), day, day)
    assert daily.loc[0, "subs_started"] == 10 and daily.loc[0, "active_end"] == 107
    assert int(channels["subs_started"].sum()) == 12 and int(channels["active_end"].sum()) == 110


def test_e3_reconcile_compares_subscription_flows(make_store):
    conn, s = make_store()
    conn.execute("update daily_channel set subs_started = subs_started + 2 where day='2026-06-09' and channel='organic'")
    from prime.window import Window
    first, day = pipeline.window_bounds(s, date(2026, 6, 10))
    w = Window(s, date(2026, 6, 10), source.read_facts(conn, first, day), source.read_channels(conn, first, day),
               source.read_tariffs(conn))
    result = checks.check_reconcile(w, day)
    assert result.status == checks.FAIL and "subs_started" in result.value


# ---------------------------------------------------------------- E4: refresh и устаревшие отчёты

def test_e4_refresh_marks_dependent_reports_stale(make_store, monkeypatch):
    conn, s = make_store()
    for d in (date(2026, 6, 10), date(2026, 6, 12), date(2026, 8, 30)):
        cli._run_day(conn, s, Loader(conn, s), d, "backfill", run_args())
    first, last = pipeline.window_bounds(s, date(2026, 6, 12))
    daily, channels = synthetic_frames(date(2026, 3, 1), last)    # тот же ряд, что в хранилище
    daily, channels = daily[daily["day"] >= first].reset_index(drop=True), channels[channels["day"] >= first]
    daily.loc[daily["day"] == date(2026, 6, 5), "revenue_kop"] += 100       # исправление в источнике
    channels.loc[(channels["day"] == date(2026, 6, 5)) & (channels["channel"] == "organic"), "revenue_kop"] += 100
    monkeypatch.setattr(source, "load_range", lambda *a: (daily, channels))
    monkeypatch.setattr(source, "load_tariffs", lambda *a: source.read_tariffs(conn))
    loader = Loader(conn, s)
    loader._engine = Mock()
    assert cli.cmd_report(conn, s, loader, run_args(date=date(2026, 6, 12), refresh=True, no_send=True)) == 0
    stale = dict(conn.execute("select report_date, stale from reports").fetchall())
    assert stale == {"2026-06-10": 1, "2026-06-12": 0, "2026-08-30": 0}


# ---------------------------------------------------------------- E5: пустой и неизвестный MCC

def test_e5_empty_and_unknown_mcc_are_separate(make_store):
    def tweak(d, row):
        if d == date(2026, 6, 9):
            row["unknown_mcc"], row["null_mcc"] = 3, 2
    conn, s = make_store(tweak=tweak)
    result = pipeline.compute(conn, s, Loader(conn, s), date(2026, 6, 10), use_external=False, alert_charts=False)
    mcc = next(c for c in result.checks if c.name == "mcc")
    assert mcc.status == checks.WARN
    assert "неизвестный код: 3" in mcc.value and "пустой: 2" in mcc.value
    conn.execute("update daily_facts set null_mcc = null where day = '2026-06-09'")  # кэш до разделения
    result = pipeline.compute(conn, s, Loader(conn, s), date(2026, 6, 10), use_external=False, alert_charts=False)
    assert "не разделены" in next(c for c in result.checks if c.name == "mcc").value


# ---------------------------------------------------------------- E8, E9: курсор и журнал запусков

def test_e8_replay_cursor_never_moves_back(tmp_path):
    conn = store.connect(tmp_path / "x.sqlite")
    with store.transaction(conn):
        store.advance_replay(conn, date(2026, 8, 20))
    with store.transaction(conn):
        store.advance_replay(conn, date(2026, 8, 18))           # медленный параллельный replay
    assert store.last_done(conn) == date(2026, 8, 20)


def test_e9_runs_record_source(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "x.sqlite")
    store.run_started(conn, "replay", None)
    monkeypatch.setenv("PRIME_RUN_SOURCE", "schedule")
    store.run_started(conn, "replay", None)
    assert [r[0] for r in conn.execute("select source from runs order by run_id")] == ["manual", "schedule"]


# ---------------------------------------------------------------- E10: дашборд

def test_e10_dashboard_explains_failed_calculation(tmp_path, monkeypatch):
    import subprocess
    from streamlit.testing.v1 import AppTest
    from prime.config import load_settings
    monkeypatch.setattr(time, "sleep", REAL_SLEEP)
    db = tmp_path / "empty.sqlite"
    sqlite3.connect(db).close()                                  # файл есть, таблиц нет
    monkeypatch.setenv("PRIME_DB_PATH", str(db))
    app = AppTest.from_file(str(load_settings().root / "dashboard/app.py"), default_timeout=30).run()
    assert not app.exception
    monkeypatch.setattr("subprocess.run", Mock(return_value=SimpleNamespace(returncode=2)))
    app.button[0].click().run()
    assert not app.exception and "вне учебной истории" in app.error[0].value
    monkeypatch.setattr("subprocess.run", Mock(side_effect=subprocess.TimeoutExpired("prime", 1)))
    app.button[0].click().run()
    assert not app.exception and "не завершился" in app.error[0].value


# ---------------------------------------------------------------- E11, E16

def test_e11_preview_does_not_overwrite_saved_charts(make_store, monkeypatch):
    conn, s = make_store(tweak=spike_22_23_aug)
    cli._run_day(conn, s, Loader(conn, s), date(2026, 8, 23), "report", run_args(no_send=True))
    chart = s.reports_dir / "2026-08-23-waterfall.png"
    stamp = chart.stat().st_mtime_ns
    s = replace(s, telegram_token="dummy", telegram_chat_id="1")
    monkeypatch.setattr(requests, "post", Mock(return_value=tg_response(200)))
    cli.cmd_preview(conn, s, Loader(conn, s), SimpleNamespace(date=date(2026, 8, 23), no_external=True))
    assert chart.stat().st_mtime_ns == stamp
    assert not conn.execute("select count(*) from outbox").fetchone()[0]


def test_e16_no_negative_zero():
    assert report.delta(0.02490, 0.02491, "share") == "0,0 п.п."
    assert report.pct(-0.00001) == "0,0%"


def test_e17_mcc_share_uses_decimal_comma(make_store):
    # На автономном наборе: «9 из 14311 (0.06%)» — единственное число сводки с точкой.
    def tweak(d, row):
        if d == date(2026, 6, 9):
            row["unknown_mcc"], row["null_mcc"] = 3, 2
    conn, s = make_store(tweak=tweak)
    result = pipeline.compute(conn, s, Loader(conn, s), date(2026, 6, 10), use_external=False, alert_charts=False)
    value = next(c for c in result.checks if c.name == "mcc").value
    assert "%" in value and "." not in value.split("(")[1].split("%")[0]


@pytest.mark.parametrize("argv,expected", [(["prime", "replay"], "prime replay за 17.08.2026 упал: RuntimeError"),
                                           (["prime", "report", "--date", "2026-08-24"],
                                            "prime report за 24.08.2026 упал: RuntimeError")])
def test_e18_failure_notice_names_report_date(make_store, monkeypatch, argv, expected):
    """Раздел 9 задания: при ошибке — «запуск за такую-то дату упал: тип ошибки», без деталей."""
    conn, settings = make_store()
    settings = replace(settings, telegram_token="dummy", telegram_chat_id="123456789",
                       replay_start=date(2026, 8, 17))
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "compute", Mock(side_effect=RuntimeError("пароль=секрет")))
    send = Mock()
    monkeypatch.setattr(telegram, "send_message", send)
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == cli.EXIT_ERROR
    text = send.call_args.args[2]
    assert expected in text
    assert "секрет" not in text

"""Проверки без сети, секретов и рабочей базы."""
import time
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from prime import bot, cli, pipeline, store, telegram
from prime.config import load_settings


@pytest.fixture
def local(tmp_path):
    settings = replace(load_settings(), db_path=tmp_path / "test.sqlite", dsn="",
                       telegram_token="dummy", telegram_chat_id="123456789")
    conn = store.connect(settings.db_path)
    yield conn, settings
    conn.close()


def test_bot_private_only(local, monkeypatch):
    conn, settings = local
    send = Mock()
    monkeypatch.setattr(telegram, "send_message", send)
    msg = {"chat": {"type": "private", "id": 123456789}, "date": time.time(),
           "from": {"id": 123456789}, "text": "/report 2026-06-10"}
    conn.execute("insert into reports (report_date, day, mode, reliable, text, created_at) "
                 "values ('2026-06-10','2026-06-09','report',1,'сводка','x')")
    for uid, change in enumerate([{"date": 1}, {"from": {"id": 42}},
                                  {"chat": {"id": 123456789, "type": "group"}}, {}, {}], 1):
        bot.handle(conn, settings, None, {"update_id": min(uid, 4), "message": msg | change})
    send.assert_called_once_with("dummy", "123456789", "Сохранённая сводка\nсводка")
    assert store.last_done(conn) is None
    assert "123456789" not in repr(settings)


@pytest.mark.parametrize("value", ["2026-08-32", "2026-09-01", "2025-01-06", "0001-01-01", "20260101"])
def test_invalid_bot_date(local, value):
    assert "Доступные даты" in bot.answer(*local, None, "/report " + value)


def test_unknown_delivery(local, monkeypatch):
    conn, settings = local
    conn.execute("insert into outbox(key,report_date,kind,text,status,created_at) "
                 "values ('a','2026-06-10','summary','hello','pending','x')")
    post = Mock(side_effect=requests.ReadTimeout)
    monkeypatch.setattr(requests, "post", post)
    assert pipeline.deliver(conn, settings) == (0, 1)
    pipeline.deliver(conn, settings)
    post.assert_called_once()
    assert conn.execute("select status from outbox").fetchone()[0] == "unknown"
    args = SimpleNamespace(key="a", decision="retry")
    assert cli.cmd_resolve(conn, settings, None, args) == 0
    monkeypatch.setattr(telegram, "send_message", Mock())
    assert pipeline.deliver(conn, settings) == (1, 0)
    assert cli.cmd_resolve(conn, settings, None, args) == 2


@pytest.mark.parametrize("start,end", [("2025-01-06","2025-01-07"), ("2026-08-31","2026-09-01"),
                                        ("2026-03-10","2026-03-09")])
def test_preflight(local, start, end):
    args = SimpleNamespace(start=date.fromisoformat(start), end=date.fromisoformat(end))
    with pytest.raises(pipeline.OutOfHistory):
        cli.cmd_backfill(*local, None, args)


def test_dashboard_empty(local, monkeypatch):
    from streamlit.testing.v1 import AppTest
    conn, settings = local
    monkeypatch.setenv("PRIME_DB_PATH", str(settings.db_path))
    app = AppTest.from_file(str(settings.root / "dashboard/app.py"), default_timeout=30).run()
    assert not app.exception
    assert app.date_input[0].value == settings.last_report_date
    run = Mock(return_value=SimpleNamespace(returncode=1))
    monkeypatch.setattr("subprocess.run", run)
    app.checkbox[0].uncheck()
    app.button[0].click().run()
    assert run.call_args.args[0][-3:] == ["2026-08-31", "--no-send", "--no-external"]
    assert app.error and not app.exception


def test_bot_new_date_without_delivery(local, monkeypatch):
    conn, settings = local
    compute = Mock(return_value=SimpleNamespace(summary="<b>данные за день</b>"))
    monkeypatch.setattr(pipeline, "compute", compute)
    answer = bot.answer(conn, settings, None, "/report 2026-08-23")
    assert "данные за день" in answer
    compute.assert_called_once_with(conn, settings, None, date(2026, 8, 23), alert_charts=False)
    assert store.last_done(conn) is None
    assert not conn.execute("select * from outbox").fetchall()


def test_last_day_queue(local, monkeypatch):
    conn, settings = local
    store.set_state(conn, "replay_last_done", settings.last_report_date.isoformat())
    deliver = Mock()
    monkeypatch.setattr(pipeline, "deliver", deliver)
    cli.cmd_replay(conn, settings, None, SimpleNamespace(no_send=True))
    deliver.assert_not_called()
    cli.cmd_replay(conn, settings, None, SimpleNamespace(no_send=False))
    deliver.assert_called_once_with(conn, settings)
    assert store.last_done(conn) == settings.last_report_date


def test_bot_allowed_ids_reply_to_sender(local, monkeypatch):
    """Разрешённый ID (например, преподаватель) получает ответ в свой чат; чужой — нет."""
    conn, settings = local
    settings = replace(settings, bot_allowed_ids=("5550001",))
    send = Mock()
    monkeypatch.setattr(telegram, "send_message", send)
    conn.execute("insert into reports (report_date, day, mode, reliable, text, created_at) "
                 "values ('2026-06-10','2026-06-09','report',1,'сводка','x')")
    for uid, who in enumerate([5550001, 7770001], 1):
        msg = {"chat": {"type": "private", "id": who}, "date": time.time(),
               "from": {"id": who}, "text": "/report 10.06.2026"}
        bot.handle(conn, settings, None, {"update_id": uid, "message": msg})
    send.assert_called_once_with("dummy", "5550001", "Сохранённая сводка\nсводка")


@pytest.mark.parametrize("text", ["/period 2026-08-20", "/period 26.08.2026 20.08.2026",
                                  "/period 2026-08-01 2026-08-20", "/report 32.08.2026", "/start", "/report 2026-8-1"])
def test_bot_help_for_bad_commands(local, text):
    answer = bot.answer(*local, None, text)
    assert "Доступные даты" in answer and "/period" in answer


def test_bot_period_from_saved_reports(local):
    conn, settings = local
    for d, rel in [("2026-08-23", 1), ("2026-08-24", 0)]:
        conn.execute("insert into reports (report_date, day, mode, reliable, text, created_at) "
                     "values (?, ?, 'report', ?, 'x', 'x')", (d, d, rel))
    conn.executemany("insert into report_metrics (report_date, period, metric, value, prev_value, reliable) "
                     "values ('2026-08-23', 'day', ?, ?, null, 1)",
                     [("revenue", 1234567.0), ("payments_ok", 4980.0), ("subs_started", 190.0), ("subs_ended", 13967.0)])
    conn.execute("insert into report_anomalies (report_date, rule, title, kind, day, fired, status) "
                 "values ('2026-08-23', 'cancellations_spike', 'Рост отмен подписок', 'business', '2026-08-22', 1, 'fired')")
    text = bot.answer(conn, settings, None, "/period 23.08.2026 2026-08-24")
    lines = text.splitlines()
    assert "сб 22.08: 1,23 млн ₽ · платежей 4 980 · новых 190 · отмен 13 967 · 🚨 Рост отмен подписок" in lines
    assert "вс 23.08: ⛔ данные за день недостоверны" in lines
    assert store.last_done(conn) is None


def test_allowed_ids_are_masked(monkeypatch):
    from prime.config import load_settings as load, secrets
    monkeypatch.setenv("TELEGRAM_ALLOWED_IDS", "5550001, abc,7770001")
    s = load()
    assert s.bot_allowed_ids == ("5550001", "7770001") and "5550001" in secrets(s) and "5550001" not in repr(s)


def test_bot_report_resends_formatted_messages_with_charts(local, monkeypatch, tmp_path):
    """/report на сохранённый день — то же оформление, что в рассылке: HTML, каскад, тревога с графиком."""
    conn, settings = local
    sent = Mock()
    monkeypatch.setattr(pipeline, "send_one", sent)
    wf, alert_png = tmp_path / "wf.png", tmp_path / "a.png"
    conn.execute("insert into reports (report_date, day, mode, reliable, text, created_at) "
                 "values ('2026-08-23','2026-08-22','report',1,'x','x')")
    conn.executemany("insert into outbox (key, report_date, kind, text, photo, status, created_at) "
                     "values (?, '2026-08-23', ?, ?, ?, 'sent', 'x')",
                     [("alert:cancellations_spike:2026-08-22", "business", "<b>🚨 Рост отмен</b>", str(alert_png)),
                      ("summary:2026-08-23", "summary", "<b>Сводка</b>", str(wf))])
    msg = {"chat": {"type": "private", "id": 123456789}, "date": time.time(),
           "from": {"id": 123456789}, "text": "/report 23.08.2026"}
    bot.handle(conn, settings, None, {"update_id": 1, "message": msg})
    assert [c.args[:4] for c in sent.call_args_list] == [
        (settings, "summary", "Сохранённая сводка\n<b>Сводка</b>", str(wf)),
        (settings, "business", "<b>🚨 Рост отмен</b>", str(alert_png))]
    assert all(c.kwargs["chat"] == "123456789" for c in sent.call_args_list)

def test_market_dates_and_sources(local, monkeypatch):
    from prime import external, report
    from prime.markup import plain

    conn, settings = local
    settings = replace(settings, external_enabled=True, currencies=("USD", "CNY"))
    for d, usd, cny in [("2026-08-22", 82.9211, 12.3343), ("2026-08-15", 84.5449, 12.4789)]:
        for code, rate in [("USD", usd), ("CNY", cny)]:
            conn.execute("insert into fx_rates values (?, ?, ?, ?)", (d, code, d, rate))
    monkeypatch.setattr(external, "ensure_moex", lambda *a, **k: (
        (date(2026, 8, 21), 2134.97), (date(2026, 8, 14), 2136.35)))
    ctx = external.context(conn, settings, date(2026, 8, 22))
    text = "\n".join(report.market_lines(ctx))
    assert "2 источника" in text and text.count("<a href=") == 2
    assert "Курс на 22.08.2026" in text and "Закрытие торгов 21.08.2026" in text
    assert "USD — 82,92 ₽" in text and "CNY — 12,33 ₽" in text and "IMOEX — 2 135 п." in text
    assert "<a " not in plain(text) and "www.cbr.ru" in plain(text) and "www.moex.com" in plain(text)
    for subset, missing in [(ctx.items[:2], "www.moex.com"), (ctx.items[2:], "www.cbr.ru")]:
        part = "\n".join(report.market_lines(external.ExternalContext(items=subset)))
        assert "1 источник" in part and missing not in part
    assert report.market_lines(external.ExternalContext()) == []

@pytest.mark.parametrize("bad", [None, {"chat": None}, {"from": None}, {"text": 22}, {"date": "now"},
                                  {"chat": {"type": "private", "id": "123456789"}}, {"date": float("nan")}])
def test_invalid_update_does_not_stop_bot(local, monkeypatch, bad):
    conn, settings = local
    send = Mock()
    monkeypatch.setattr(telegram, "send_message", send)
    valid = {"chat": {"type": "private", "id": 123456789}, "from": {"id": 123456789},
             "date": time.time(), "text": "/help"}
    bot.handle(conn, settings, None, {"update_id": 12, "message": None if bad is None else valid | bad})
    send.assert_not_called()
    bot.handle(conn, settings, None, {"update_id": 13, "message": valid})
    assert send.call_count == 1
    assert send.call_args.args[1] == "123456789"


def test_buttons_access_and_routing(local, monkeypatch):
    conn, settings = local
    call = Mock()
    monkeypatch.setattr(telegram, "_call", call)
    monkeypatch.setattr(pipeline, "compute", Mock(return_value=object()))
    monkeypatch.setattr(bot.mobile, "page", lambda result, tab: tab)
    chat = int(settings.telegram_chat_id)
    query = {"from": {"id": chat}, "message": {"message_id": 44, "chat": {"id": chat, "type": "private"}},
             "id": "test", "data": "day:d:28.08.2026"}
    for change in ({"from": {"id": 567}}, {"message": {"chat": {"id": chat, "type": "group"}}}):
        bot._callback(conn, settings, None, query | change)
    call.assert_not_called()
    bot._callback(conn, settings, None, query)
    assert [x.args[1] for x in call.call_args_list] == ["answerCallbackQuery", "editMessageText"]
    data = call.call_args.args[2]
    assert data["message_id"] == 44 and data["text"] == "d" and data["chat_id"] == str(chat)
    assert "day:m:28.08.2026" in data["reply_markup"]
    assert store.last_done(conn) is None


def test_period_buttons(local, monkeypatch):
    conn, settings = local
    call = Mock()
    monkeypatch.setattr(telegram, "_call", call)
    monkeypatch.setattr(bot, "_day_values", lambda c, s, l, d: (d, {}, False, []))
    first, last = date(2026, 8, 18), date(2026, 8, 31)
    assert bot._valid_period(settings, first, last)
    assert not bot._valid_period(settings, date(2026, 8, 17), last)
    for mid in (None, 12):
        bot._send_period(conn, settings, None, "123456789", first, last, bool(mid), mid)
        assert call.call_args.args[1] == ("editMessageMedia" if mid else "sendPhoto")
        assert "period:" in call.call_args.args[2]["reply_markup"]
    assert not conn.execute("select 1 from outbox").fetchall()

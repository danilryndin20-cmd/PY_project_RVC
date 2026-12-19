import json
import time
from datetime import date
from unittest.mock import Mock

from prime import bot, config, datepicker, store, telegram


def test_month_limits():
    s = config.load_settings()
    _, rows = datepicker.view(s, "p", first=date(2026, 8, 20))
    buttons = {b["text"]: b["callback_data"] for row in rows for b in row}
    assert "19" not in buttons and "14 дней" not in buttons
    assert buttons["7 дней"] == buttons["26"]
    assert datepicker.parse(s, buttons["26"][4:]) == ("period", (date(2026, 8, 20), date(2026, 8, 26)))
    assert datepicker.parse(s, "end:2026-07-30:2026-08-12")[0] == "period"
    for action in ["end:2026-07-30:2026-08-13", "end:2026-08-02:2026-08-01",
                   "pick:r:2025-01-06", "pick:r:2026-09-01", "pick:r:2026-02-30"]:
        assert datepicker.parse(s, action)[0] == "ignore"
    for year in (2025, 2026):
        for month in range(1, 13 if year == 2025 else 9):
            _, rows = datepicker.view(s, "r", date(year, month, 1))
            assert all(len(row) <= 8 for row in rows)
            assert all(len(b["callback_data"].encode()) <= 64 for row in rows for b in row)


def test_calendar_flow(tmp_path, monkeypatch):
    from dataclasses import replace
    s = replace(config.load_settings(), telegram_chat_id="1234567", telegram_token="dummy")
    db = store.connect(tmp_path / "cal.sqlite")
    calls, send, period = Mock(), Mock(), Mock()
    monkeypatch.setattr(telegram, "_call", calls)
    monkeypatch.setattr(bot.pipeline, "send_one", send)
    monkeypatch.setattr(bot, "_send_period", period)
    monkeypatch.setattr(bot, "rich_report", lambda *a: [("summary", a[-1], None)])
    sender = {"id": 1234567}
    msg = {"chat": dict(sender, type="private"), "from": sender, "date": time.time(), "message_id": 8}

    def click(label):
        markup = json.loads(calls.call_args.args[2]["reply_markup"])
        data = next(b["callback_data"] for row in markup["inline_keyboard"] for b in row if b["text"] == label)
        bot._callback(db, s, None, {"id": "test", "message": msg, "from": sender, "data": data})

    bot.handle(db, s, None, {"update_id": 1, "message": dict(msg, text="/period")})
    click("‹")
    click("30")
    click("›")
    click("3")
    assert period.call_args.args[-2:] == (date(2026, 7, 30), date(2026, 8, 3))
    bot.handle(db, s, None, {"update_id": 2, "message": dict(msg, text="/report")})
    click("23")
    assert send.call_args.args[2] == "/report 23.08.2026"
    assert store.last_done(db) is None
    db.close()

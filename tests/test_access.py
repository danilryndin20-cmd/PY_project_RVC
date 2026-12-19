import json
import time
from dataclasses import replace
from unittest.mock import Mock

import pytest

from prime import access, bot, config, store, telegram


@pytest.fixture
def env(tmp_path, monkeypatch):
    s = replace(config.load_settings(), telegram_chat_id="10001", bot_allowed_ids=("10002", "10003"),
                telegram_token="dummy")
    db = store.connect(tmp_path / "users.sqlite")
    api = Mock()
    monkeypatch.setattr(telegram, "_call", api)
    yield db, s, api
    db.close()


def message(db, s, who, text, username="Visitor", kind="private"):
    seq = int(store.get_state(db, "bot_offset") or 1)
    bot.handle(db, s, None, {"update_id": seq, "message": {
        "chat": {"id": who, "type": kind}, "date": time.time(), "text": text,
        "from": {"id": who, "username": username, "first_name": "A<B>"}}})


@pytest.mark.parametrize("admin", [10001, 10002, 10003])
def test_access_cycle(env, admin):
    db, s, api = env
    message(db, s, admin, "/start")
    assert "Доступ" in api.call_args.args[2]["reply_markup"]
    message(db, s, 10004, "/start", kind="group")
    assert db.execute("select count(*) from bot_guests").fetchone()[0] == 0
    api.reset_mock()
    message(db, s, 10004, "/start")
    reviews = [call.args[2] for call in api.call_args_list if "reply_markup" in call.args[2]]
    assert {r["chat_id"] for r in reviews} == {"10001", "10002", "10003"}
    review = reviews[0]
    api.reset_mock()
    message(db, s, 10004, "/start")
    assert api.call_count == 1
    assert "A&lt;B&gt;" in review["text"]
    action = json.loads(review["reply_markup"])["inline_keyboard"][0][0]["callback_data"]
    assert not access.allowed(db, s, 10004)
    access.manage(db, s, "10004", 1, action)
    assert not access.allowed(db, s, 10004)
    access.manage(db, s, str(admin), 1, action)
    assert access.allowed(db, s, 10004)
    assert "Доступ" not in api.call_args.args[2]["reply_markup"]
    message(db, s, 10005, "/start")
    assert db.execute("select active from bot_guests where account=10005").fetchone()[0] == 0
    assert not access.allowed(db, s, 10005)
    message(db, s, 10004, "@another", "renamed")
    assert not db.execute("select 1 from bot_guests where nickname='another'").fetchone()
    message(db, s, 10004, "📊 Отчёт за день", "renamed")
    assert "Выберите дату" in api.call_args.args[2]["text"]
    access.manage(db, s, "10003", 2, action.replace(":yes:", ":remove:"))
    assert not access.allowed(db, s, 10004)
    access.manage(db, s, str(admin), 1, action)
    assert not access.allowed(db, s, 10004)
    assert store.last_done(db) is None


def test_request_expiry(env):
    db, s, api = env
    message(db, s, 10004, "/start")
    db.execute("update bot_guests set expires=1")
    message(db, s, 10004, "/start")
    assert not access.allowed(db, s, 10004)
    access.panel(db, s, "10001")
    assert db.execute("select active from bot_guests").fetchone()[0] == 0


@pytest.mark.parametrize("command", ["@ViSiTor", "/add @visitor"])
def test_instant_access(env, command):
    db, s, api = env
    message(db, s, 10002, command)
    message(db, s, 10005, "/start", "another")
    assert not access.allowed(db, s, 10005)
    api.reset_mock()
    message(db, s, 10004, "/start")
    assert access.allowed(db, s, 10004)
    assert api.call_count == 1 and api.call_args.args[2]["chat_id"] == "10004"
    message(db, s, 10004, "/add @extra")
    assert not db.execute("select 1 from bot_guests where nickname='extra'").fetchone()
    message(db, s, 10006, "/start")
    assert not access.allowed(db, s, 10006)


def test_no_username_and_first_decision_wins(env):
    db, s, api = env
    message(db, s, 10004, "/start", None)
    key = db.execute("select ref from bot_guests").fetchone()[0]
    access.manage(db, s, "10003", 1, "guest:no:"+key)
    access.manage(db, s, "10001", 2, "guest:yes:"+key)
    assert not access.allowed(db, s, 10004)


def test_invite_without_deadline(env, monkeypatch):
    db, s, api = env
    message(db, s, 10002, "/add @visitor")
    assert "бессрочное" in api.call_args.args[2]["text"]
    assert db.execute("select expires from bot_guests").fetchone()[0] == 0
    future = time.time() + 10 * 365 * 86400
    monkeypatch.setattr(time, "time", lambda: future)
    access.panel(db, s, "10003")
    message(db, s, 10004, "/start")
    assert access.allowed(db, s, 10004)
    message(db, s, 10005, "/start")
    assert not access.allowed(db, s, 10005)


def test_cancel_permanent_invite(env):
    db, s, api = env
    message(db, s, 10001, "@visitor")
    ref = db.execute("select ref from bot_guests").fetchone()[0]
    access.manage(db, s, "10002", 4, "guest:remove:"+ref)
    message(db, s, 10004, "/start")
    assert not access.allowed(db, s, 10004)

"""Личные приглашения в Telegram. Права команды задаются только конфигурацией."""
import json
import logging
import re
import secrets
import time

from prime import store, telegram
from prime.markup import esc

KEYS = {"📊 Отчёт за день": "/report", "📅 За период": "/period", "❔ Помощь": "/help", "🔐 Доступ": "/access"}
REQUEST_TTL = 86400
NO_EXPIRY = 0
log = logging.getLogger(__name__)


def team(s, uid):
    return str(uid) in {s.telegram_chat_id, *s.bot_allowed_ids}


def allowed(db, s, uid):
    return team(s, uid) or db.execute("SELECT 1 FROM bot_guests WHERE account=? AND active=1",
                                      (str(uid),)).fetchone() is not None


def home(s, uid):
    labels = list(KEYS)
    keyboard = [labels[:2], labels[2:] if team(s, uid) else labels[2:3]]
    text = ("<b>ПРАЙМ · Мониторинг подписки</b>\n\n"
            "📊 <b>Отчёт за день</b>\nВыручка, подписки, отток и причины изменений.\n\n"
            "📅 <b>За период</b>\nСравнение по дням и аномалии за 1–14 дней.\n\n"
            "<i>Отчёт на 23 августа показывает данные за 22 августа по UTC.</i>")
    if team(s, uid):
        text += "\n\nЧтобы пригласить гостя, отправьте его @username."
    telegram._call(s.telegram_token, "sendMessage", {
        "chat_id": str(uid), "text": text, "parse_mode": "HTML",
        "reply_markup": json.dumps({"keyboard": keyboard, "resize_keyboard": True,
                                    "is_persistent": True}, ensure_ascii=False)})


def _purge(db):
    db.execute("DELETE FROM bot_guests WHERE active=0 AND expires<>0 AND expires<=?", (time.time(),))


def _button(label, action, key):
    return {"text": label, "callback_data": f"guest:{action}:{key}"}


def _label(row):
    nick = row["nickname"]
    return "ID " + row["account"] if nick.startswith("#") else "@" + nick


def _review(s, to, row):
    text = (f"<b>Открыть отчёты ПРАЙМ?</b>\n{_label(row)} · {esc(row['name'])}\n"
            f"Telegram ID <code>{row['account']}</code>\n\nГость сможет читать отчёты без права приглашать.")
    telegram.calendar_message(s.telegram_token, to, text, [[_button("Разрешить", "yes", row["ref"]),
                                                           _button("Отклонить", "no", row["ref"])]])


def invite(db, s, uid, text):
    if not team(s, uid):
        return
    _purge(db)
    nick = text.strip().lower()
    if not re.fullmatch(r"@[a-z][a-z0-9_]{0,31}", nick):
        reply = "Отправьте ник одним сообщением, например @username или /add @username."
    else:
        old = db.execute("SELECT * FROM bot_guests WHERE nickname=?", (nick[1:],)).fetchone()
        if old and old["active"]:
            reply = "Ник уже указан в списке доступа. Проверьте аккаунт через /access."
        elif old and old["account"]:
            _review(s, str(uid), old)
            return
        else:
            # Новый ref исключает подтверждение или отмену устаревшей кнопкой.
            db.execute("INSERT OR REPLACE INTO bot_guests(ref,nickname,inviter,expires) VALUES (?,?,?,?)",
                       (secrets.token_hex(10), nick[1:], "auto:"+str(uid), NO_EXPIRY))
            reply = (f"{nick} может войти без подтверждения. Приглашение бессрочное. Для входа нажмите /start. "
                     "Отмена — /access.")
    telegram.send_message(s.telegram_token, str(uid), reply)


def claim(db, s, sender):
    if sender.get("is_bot"):
        return
    uid = str(sender["id"])
    nick = sender.get("username")
    nick = nick.lower() if isinstance(nick, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,31}", nick) else None
    name = " ".join(str(sender.get("first_name", "")).split())[:60]
    _purge(db)
    existing = db.execute("SELECT * FROM bot_guests WHERE account=?", (uid,)).fetchone()
    slot = db.execute("SELECT * FROM bot_guests WHERE nickname=?", (nick,)).fetchone()
    if (slot and slot["account"] is None and slot["inviter"].startswith("auto:")
            and team(s, slot["inviter"][5:])
            and (slot["expires"] == NO_EXPIRY or slot["expires"] > time.time())):
        with store.transaction(db):
            db.execute("DELETE FROM bot_guests WHERE account=? AND active=0", (uid,))
            db.execute("UPDATE bot_guests SET account=?,name=?,active=1 WHERE ref=? AND account IS NULL",
                       (uid, name, slot["ref"]))
        home(s, uid)
        return
    if existing:
        telegram.send_message(s.telegram_token, uid, "Заявка уже на рассмотрении.")
        return
    # Ник может перейти другому человеку. Не наследуем привязку предыдущего владельца.
    key = secrets.token_hex(10)
    db.execute("INSERT INTO bot_guests(ref,nickname,inviter,expires,account,name) VALUES (?,?,?,?,?,?)",
               (key, nick if nick and not slot else "#"+uid, "", time.time()+REQUEST_TTL, uid, name))
    row = db.execute("SELECT * FROM bot_guests WHERE ref=?", (key,)).fetchone()
    for admin in dict.fromkeys([s.telegram_chat_id, *s.bot_allowed_ids]):
        try:
            _review(s, admin, row)
        except telegram.TelegramError:
            log.warning("Не доставлено уведомление о заявке. Заявка доступна через /access.")
    telegram.send_message(s.telegram_token, uid, "Заявка на доступ создана. Дождитесь решения команды.")


def panel(db, s, uid, page=0):
    if not team(s, uid):
        return
    _purge(db)
    rows = db.execute("SELECT * FROM bot_guests ORDER BY expires DESC LIMIT 9 OFFSET ?", (page*8,)).fetchall()
    buttons = [[_button("＋ Добавить участника", "add", "new")]]
    for row in rows[:8]:
        state = "Доступ" if row["active"] else "Заявка" if row["account"] else "До отмены" if not row["expires"] else "Ожидание"
        buttons.append([_button(f"{state} · {_label(row)}", "show", row["ref"])])
    nav = []
    if page:
        nav.append(_button("‹ Назад", "page", page-1))
    if len(rows) > 8:
        nav.append(_button("Далее ›", "page", page+1))
    if nav:
        buttons.append(nav)
    telegram.calendar_message(s.telegram_token, str(uid),
        "<b>Доступ к отчётам</b>\n\nОтправьте @username до первого /start гостя для автоматического входа. "
        "Приглашения действуют до отмены.\n\n" +
        ("Выберите запись для управления. Ник указан на момент приглашения." if rows else "Список гостей пуст."), buttons)


def manage(db, s, uid, mid, data):
    if not team(s, uid):
        return
    if data == "guest:add:new":
        invite(db, s, uid, "")
        return
    if m := re.fullmatch(r"guest:page:([0-9]{1,5})", data):
        panel(db, s, uid, int(m[1]))
        return
    m = re.fullmatch(r"guest:(show|yes|no|remove):([a-f0-9]{20})", data)
    if not m:
        return
    _purge(db)
    action, key = m.groups()
    row = db.execute("SELECT * FROM bot_guests WHERE ref=?", (key,)).fetchone()
    token = s.telegram_token
    if not row:
        telegram.calendar_message(token, uid, "Запись удалена или заявка истекла.", [], mid)
        return
    nick, guest = _label(row), row["account"]
    if action == "show":
        if guest and not row["active"]:
            _review(s, uid, row)
        else:
            title = f"Закрыть доступ {nick} · ID {guest}?" if guest else f"Отменить приглашение {nick}?"
            telegram.calendar_message(token, uid, title, [[_button("Да, закрыть", "remove", key)]])
        return
    if action in ("yes", "no"):
        if row["active"] or not guest:
            telegram.calendar_message(token, uid, "Заявка уже обработана.", [], mid)
            return
        if action == "yes":
            updated = db.execute("UPDATE bot_guests SET active=1 WHERE ref=? AND active=0", (key,))
            if updated.rowcount:
                telegram.calendar_message(token, uid, f"Доступ открыт для {nick}.", [], mid)
                home(s, guest)
            return
        db.execute("DELETE FROM bot_guests WHERE ref=? AND active=0", (key,))
        telegram.calendar_message(token, uid, "Заявка отклонена.", [], mid)
        telegram.send_message(token, guest, "Заявка на доступ отклонена.")
    elif action == "remove":
        db.execute("DELETE FROM bot_guests WHERE ref=?", (key,))
        telegram.calendar_message(token, uid, f"Доступ закрыт для {nick}.", [], mid)

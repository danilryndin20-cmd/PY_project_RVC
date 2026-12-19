"""Регистрация меню только в разрешённых чатах. JSON резервной копии передаётся через stdin при откате."""
import json
import sys

from prime import config, datepicker, telegram


def main():
    settings = config.load_settings()
    chats = sorted({settings.telegram_chat_id, *settings.bot_allowed_ids})
    if not all(c.isdecimal() for c in chats):
        raise ValueError("Нужны ID личных чатов")

    def api(method, fields):
        return telegram._call(settings.telegram_token, method, fields)["result"]

    def scope(cid):
        return {"scope": json.dumps({"type": "chat", "chat_id": int(cid)})}

    def read():
        return {c: api("getMyCommands", scope(c)) for c in chats}

    action = sys.argv[1]
    if action == "backup":
        print(json.dumps(read()))
        return
    target = (json.load(sys.stdin) if action == "restore"
              else {c: datepicker.COMMANDS for c in chats})
    if target.keys() != set(chats):
        raise ValueError("Список чатов изменился")
    if action in ("apply", "restore"):
        for cid, commands in target.items():
            if commands:
                api("setMyCommands", dict(scope(cid), commands=json.dumps(commands)))
            else:
                api("deleteMyCommands", scope(cid))
    elif action != "check":
        raise ValueError("backup / apply / check / restore")
    if read() != target:
        raise RuntimeError("Меню не совпадает с ожидаемым")
    print(f"Проверено чатов: {len(chats)}")


if __name__ == "__main__":
    main()

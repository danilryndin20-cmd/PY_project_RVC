#!/usr/bin/env bash
# Шаг 5 (по желанию). Бот на сервере круглосуточно: /report ДАТА и /period С ПО в личном чате.
#
#   sudo bash /home/prime/prime-monitor/deploy/05-enable-bot.sh [пользователь] [папка]
#
# Кто может писать боту: владелец (TELEGRAM_CHAT_ID) и TELEGRAM_ALLOWED_IDS из .env — ID через запятую.
# Restart=always — после сбоя или перезагрузки бот поднимается сам. Позицию replay и очередь он не меняет.
# Не держите одновременно `prime bot` на ноутбуке с тем же токеном: getUpdates допускает одного получателя.
set -euo pipefail

APP_USER="${1:-prime}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6 || true)"
APP_DIR="${2:-$APP_HOME/prime-monitor}"
UNIT=/etc/systemd/system/prime-bot.service

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "нужны права администратора: sudo bash $0"
[ -n "$APP_HOME" ] || fail "нет пользователя $APP_USER (шаг 1)"
[ -x "$APP_DIR/.venv/bin/prime" ] || fail "нет $APP_DIR/.venv/bin/prime (шаг 2)"
[ -f "$APP_DIR/logs/preflight.ok" ] || fail "нет logs/preflight.ok: сначала шаг 3 (03-preflight.sh)"
grep -Eq '^TELEGRAM_TOKEN=.+' "$APP_DIR/.env" || fail "в .env нет TELEGRAM_TOKEN"
grep -Eq '^TELEGRAM_CHAT_ID=[0-9]+$' "$APP_DIR/.env" || fail "в .env нет числового TELEGRAM_CHAT_ID"

sed -e "s|^User=.*|User=$APP_USER|" \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=$APP_DIR|" \
    -e "s|^ExecStart=.*|ExecStart=$APP_DIR/.venv/bin/prime bot|" \
    "$APP_DIR/schedule/prime-bot.service" > "$UNIT.tmp"
mv "$UNIT.tmp" "$UNIT"
chmod 644 "$UNIT"
systemd-analyze verify "$UNIT" || fail "юнит не прошёл systemd-analyze verify"
systemctl daemon-reload
systemctl enable --now prime-bot.service
sleep 3
systemctl is-active --quiet prime-bot.service || fail "бот не запустился: journalctl -u prime-bot -n 50"
printf '[OK] prime-bot запущен. Проверка: напишите боту /report 2026-08-23 из разрешённого аккаунта.\n'

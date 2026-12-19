#!/usr/bin/env bash
# Шаг 4. Включение расписания systemd. Запускает администратор, после успешного шага 3:
#
#   sudo bash /home/prime/prime-monitor/deploy/04-enable-timer.sh [пользователь] [папка] [ЧЧ:ММ]
#
# Юниты берутся из schedule/ и получают пути этого сервера (deploy/server_tools.py units).
# Таймер: раз в сутки (по умолчанию 09:00 по Москве), Persistent=true — пропущенный из-за
# выключения запуск выполняется после загрузки; WantedBy=timers.target — включается сам после reboot.
# Повторный запуск безопасен: юниты перезаписываются, таймер остаётся включённым.
set -euo pipefail

APP_USER="${1:-prime}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6 || true)"
APP_DIR="${2:-$APP_HOME/prime-monitor}"
AT="${3:-09:00}"
UNIT_DIR=/etc/systemd/system

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "нужны права администратора: sudo bash $0"
[ -n "$APP_HOME" ] || fail "нет пользователя $APP_USER (шаг 1)"
[ -x "$APP_DIR/.venv/bin/prime" ] || fail "нет $APP_DIR/.venv/bin/prime (шаг 2)"
[ -f "$APP_DIR/logs/preflight.ok" ] || fail "нет logs/preflight.ok: сначала шаг 3 (03-preflight.sh)"
if [ "$APP_DIR/.env" -nt "$APP_DIR/logs/preflight.ok" ]; then
  fail ".env менялся после проверки: повторите шаг 3"
fi

if grep -Eq '^[^#]*prime replay' <<<"$(crontab -l -u "$APP_USER" 2>/dev/null)"; then
  fail "у $APP_USER уже есть replay в crontab. Два расписания — двойные запуски. Уберите строку: crontab -e -u $APP_USER"
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
chown "$APP_USER" "$tmp"   # юниты рисует пользователь системы, ему нужна запись
runuser -u "$APP_USER" -- "$APP_DIR/.venv/bin/python" "$APP_DIR/deploy/server_tools.py" units \
  --user "$APP_USER" --dir "$APP_DIR" --at "$AT" --out "$tmp"

systemd-analyze verify "$tmp/prime-replay.service" "$tmp/prime-replay.timer" \
  || fail "systemd-analyze verify нашёл ошибки в юнитах"

install -m 644 "$tmp/prime-replay.service" "$UNIT_DIR/prime-replay.service"
install -m 644 "$tmp/prime-replay.timer" "$UNIT_DIR/prime-replay.timer"
systemctl daemon-reload
systemctl enable --now prime-replay.timer

echo
echo "Пробный запуск в окружении юнита (только prime status — день не обрабатывается, журнал запусков не меняется):"
systemd-run --wait --pipe --quiet --uid="$APP_USER" --gid="$(id -gn "$APP_USER")" \
  -p WorkingDirectory="$APP_DIR" -p UMask=0077 -E PYTHONUTF8=1 -E PRIME_RUN_SOURCE=test \
  "$APP_DIR/.venv/bin/prime" status || fail "prime status в окружении юнита не прошёл"

echo
systemctl is-enabled prime-replay.timer
systemctl list-timers prime-replay.timer --all --no-pager
cat <<EOF

Расписание включено. replay руками больше не запускайте: в журнале должны быть плановые запуски.
Проверка после первого запуска и после перезагрузки:
  sudo bash $APP_DIR/deploy/check.sh $APP_USER $APP_DIR
EOF

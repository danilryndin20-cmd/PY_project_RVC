#!/usr/bin/env bash
# Проверка сервера по требованиям дополнительного задания. Лучше через sudo (видно всё),
# но работает и от пользователя системы.
#
#   sudo bash /home/prime/prime-monitor/deploy/check.sh [пользователь] [папка] [дней]
#
# Проверяет: таймер включён и переживает перезагрузку, юниты совпадают с репозиторием,
# плановые запуски есть за каждый из последних 7 дней, даты отчётов идут подряд,
# был запуск после последней загрузки, история не кончится до защиты, .env закрыт,
# часы синхронизированы, место на диске есть. Код 0 — без FAIL.
set -uo pipefail

# -e не ставим намеренно: проверка идёт до конца и показывает все замечания сразу.
APP_USER="${1:-}"
if [ -z "$APP_USER" ]; then
  if [ "$(id -u)" -eq 0 ]; then APP_USER=prime; else APP_USER="$(id -un)"; fi
fi
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
APP_DIR="${2:-$APP_HOME/prime-monitor}"
DAYS="${3:-7}"
PY="$APP_DIR/.venv/bin/python"
FAILS=0

ok()   { printf '[OK  ] %s\n' "$1"; }
warn() { printf '[WARN] %s\n' "$1"; }
bad()  { printf '[FAIL] %s\n' "$1"; FAILS=$((FAILS + 1)); }
as_app() {
  if [ "$(id -u)" -eq 0 ]; then runuser -u "$APP_USER" -- "$@"; else "$@"; fi
}

echo "Сервер $(hostname), $(date -Is), пользователь $APP_USER, папка $APP_DIR"
echo

# --- расписание
if systemctl is-enabled --quiet prime-replay.timer 2>/dev/null; then
  ok "таймер включён (enabled): запустится сам после перезагрузки"
else
  bad "таймер не включён: sudo systemctl enable --now prime-replay.timer"
fi
if systemctl is-active --quiet prime-replay.timer 2>/dev/null; then
  ok "таймер активен; следующий запуск: $(systemctl show prime-replay.timer -p NextElapseUSecRealtime --value)"
else
  bad "таймер не активен"
fi
if [ "$(systemctl show prime-replay.timer -p Persistent --value 2>/dev/null)" = "yes" ]; then
  ok "Persistent=yes: пропущенный при выключении запуск выполнится после загрузки"
else
  bad "у таймера нет Persistent=true"
fi
result="$(systemctl show prime-replay.service -p Result --value 2>/dev/null)"
status="$(systemctl show prime-replay.service -p ExecMainStatus --value 2>/dev/null)"
if [ "$result" = "success" ]; then
  ok "последний запуск службы: success (код $status)"
else
  warn "последний запуск службы: ${result:-нет данных} (код ${status:-?}); journalctl -u prime-replay -n 50"
fi
if grep -Eq '^[^#]*prime replay' <<<"$(crontab -l -u "$APP_USER" 2>/dev/null)"; then
  bad "replay есть и в crontab: два расписания"
fi

# --- юниты совпадают с репозиторием
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
[ "$(id -u)" -eq 0 ] && chown "$APP_USER" "$tmp"
at="$(sed -n 's/^OnCalendar=\*-\*-\* \([0-9][0-9]:[0-9][0-9]\):00.*/\1/p' /etc/systemd/system/prime-replay.timer 2>/dev/null)"
if as_app "$PY" "$APP_DIR/deploy/server_tools.py" units --user "$APP_USER" --dir "$APP_DIR" --at "${at:-09:00}" \
     --out "$tmp" >/dev/null; then
  if diff -q "$tmp/prime-replay.service" /etc/systemd/system/prime-replay.service >/dev/null 2>&1 \
     && diff -q "$tmp/prime-replay.timer" /etc/systemd/system/prime-replay.timer >/dev/null 2>&1; then
    ok "установленные юниты совпадают с schedule/ репозитория"
  else
    warn "юниты отличаются от репозитория: sudo bash $APP_DIR/deploy/04-enable-timer.sh"
  fi
else
  bad "не удалось построить юниты из репозитория"
fi

# --- журнал запусков
boot="$(uptime -s 2>/dev/null || true)"
echo
if as_app "$PY" "$APP_DIR/deploy/server_tools.py" runs --days "$DAYS" ${boot:+--boot "$boot"}; then
  :
else
  FAILS=$((FAILS + 1))
fi
echo

# --- окружение
if [ -f "$APP_DIR/.env" ]; then
  mode="$(stat -c %a "$APP_DIR/.env")"
  owner="$(stat -c %U "$APP_DIR/.env")"
  if [ "$mode" = "600" ] && [ "$owner" = "$APP_USER" ]; then ok ".env: 600, владелец $owner"; else bad ".env: права $mode, владелец $owner (нужно 600 и $APP_USER)"; fi
else
  bad "нет $APP_DIR/.env"
fi
if [ -d "$APP_DIR/.git" ]; then
  if as_app git -C "$APP_DIR" ls-files --error-unmatch .env >/dev/null 2>&1; then bad ".env под Git"; else ok ".env не под Git"; fi
fi
if [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = "yes" ]; then ok "часы синхронизированы"; else warn "часы не синхронизированы (timedatectl set-ntp true)"; fi
free_mb="$(df -Pm "$APP_DIR" | awk 'NR==2 {print $4}')"
if [ "${free_mb:-0}" -gt 500 ]; then ok "свободно на диске: ${free_mb} МБ"; else bad "мало места на диске: ${free_mb} МБ"; fi
errors="$(journalctl -u prime-replay.service --since "$DAYS days ago" -p err --no-pager -q 2>/dev/null | wc -l)"
if [ "$errors" -eq 0 ]; then ok "ошибок в journalctl за $DAYS дн. нет"; else warn "строк с ошибками в journalctl за $DAYS дн.: $errors (journalctl -u prime-replay -p err)"; fi

echo
if [ "$FAILS" -eq 0 ]; then
  echo "ИТОГ: замечаний уровня FAIL нет"
  exit 0
fi
echo "ИТОГ: FAIL — $FAILS"
exit 1

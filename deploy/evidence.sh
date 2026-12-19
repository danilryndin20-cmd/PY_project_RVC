#!/usr/bin/env bash
# Доказательства для защиты: конфигурация развёртывания без секретов, расписание,
# журнал запусков, отчёты, которые система сформировала сама. От пользователя системы:
#
#   bash ~/prime-monitor/deploy/evidence.sh [дней]
#
# Результат: evidence/<время>/ и архив evidence/<время>.tar.gz. Папка evidence/ в .gitignore.
# Перед упаковкой папка проверяется на значения из .env и строки, похожие на токены и пароли.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
DAYS="${1:-8}"
PY="$APP_DIR/.venv/bin/python"
stamp="$(date +%Y%m%d-%H%M)"
out="evidence/$stamp"
mkdir -p "$out"
umask 077

{
  echo "Сервер: $(hostname), выгрузка $(date -Is)"
  echo "Загрузка системы: $(uptime -s 2>/dev/null || echo нет данных)"
  echo "Версия: $(git rev-parse --short HEAD 2>/dev/null || echo нет) $(git log -1 --format=%cs 2>/dev/null || true)"
  echo "Пользователь: $(id -un), папка: $APP_DIR"
} > "$out/00-server.txt"

for unit in prime-replay.service prime-replay.timer; do
  cp "/etc/systemd/system/$unit" "$out/10-$unit" 2>/dev/null || echo "нет /etc/systemd/system/$unit" > "$out/10-$unit"
done
{
  systemctl is-enabled prime-replay.timer 2>&1 || true
  systemctl list-timers prime-replay.timer --all --no-pager 2>&1 || true
  echo
  systemctl status prime-replay.timer --no-pager 2>&1 || true
} > "$out/11-timer.txt"

"$PY" deploy/server_tools.py runs --days "$((DAYS - 1))" --markdown --boot "$(uptime -s)" > "$out/20-runs.md" 2>&1 || true
"$APP_DIR/.venv/bin/prime" status > "$out/21-status.txt" 2>&1 || true
journalctl -u prime-replay.service --since "$DAYS days ago" --no-pager -o short-iso > "$out/22-journal.txt" 2>&1 \
  || echo "journalctl недоступен этому пользователю (нужна группа systemd-journal)" > "$out/22-journal.txt"
tail -n 300 logs/prime.log > "$out/23-prime-log-tail.txt" 2>/dev/null || true

{
  echo "Отчёты в reports/ за последние $DAYS дн. (сформированы системой):"
  find reports -maxdepth 1 -name '*.md' -mtime "-$DAYS" -printf '%TY-%Tm-%Td %TH:%TM  %f\n' 2>/dev/null | sort
} > "$out/30-reports.txt"
mkdir -p "$out/reports"
find reports -maxdepth 1 -name '*.md' -mtime "-$DAYS" -exec cp {} "$out/reports/" \; 2>/dev/null || true

{
  echo "Права .env: $(stat -c '%a %U' .env 2>/dev/null || echo 'нет файла')"
  echo "Заполненные ключи (без значений):"
  grep -Eo '^[A-Z_]+=.' .env 2>/dev/null | cut -d= -f1 | sed 's/^/  /' || true
  echo "Под Git: $(git ls-files --error-unmatch .env >/dev/null 2>&1 && echo ДА || echo нет)"
} > "$out/40-env.txt"

if ! "$PY" deploy/server_tools.py scan "$out"; then
  echo "[FAIL] в выгрузке найден секрет: архив не собран, папка $out удалена" >&2
  rm -rf "$out"
  exit 1
fi
tar -czf "evidence/$stamp.tar.gz" -C evidence "$stamp"
echo "Готово: $APP_DIR/evidence/$stamp.tar.gz"

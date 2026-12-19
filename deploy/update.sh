#!/usr/bin/env bash
# Обновление до новой версии из Git. От пользователя системы:
#
#   bash ~/prime-monitor/deploy/update.sh
#
# Порядок: дождаться конца текущего запуска → резервная копия хранилища → git pull --ff-only →
# uv sync --locked → тесты. Если тесты упали, код откатывается на прежнюю версию, чтобы
# плановый запуск не сломался. Расписание и .env не меняются; схема SQLite обновляется сама.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
export PATH="$HOME/.local/bin:$PATH"

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || fail "не от root: sudo -iu <пользователь> bash $0"
[ -d .git ] || fail "это не клон Git"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  git status --short
  fail "в рабочей копии сервера есть правки. Сервер обновляется только из Git: перенесите их в репозиторий"
fi

for _ in $(seq 1 60); do
  systemctl is-active --quiet prime-replay.service 2>/dev/null || break
  echo "идёт плановый запуск, жду…"
  sleep 10
done
systemctl is-active --quiet prime-replay.service 2>/dev/null && fail "плановый запуск идёт больше 10 минут, обновление отложено"

old="$(git rev-parse HEAD)"
uv run prime backup
git pull --ff-only
new="$(git rev-parse HEAD)"
if [ "$old" = "$new" ]; then
  echo "Новых коммитов нет ($(git rev-parse --short HEAD))"
fi

rollback() {
  echo "Откат на $old" >&2
  git reset --keep "$old"
  uv sync --locked
  echo "$(date -Is) update $old -> $new FAILED, rolled back" >> logs/updates.log
}

if ! uv sync --locked; then rollback; fail "uv sync --locked не прошёл (uv.lock не совпадает с pyproject.toml?)"; fi
if ! uv run python -m pytest -q; then rollback; fail "тесты новой версии не прошли, сервер оставлен на прежней"; fi

mkdir -p logs
echo "$(date -Is) update $old -> $new ok" >> logs/updates.log
uv run prime status

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
at="$(sed -n 's/^OnCalendar=\*-\*-\* \([0-9][0-9]:[0-9][0-9]\):00.*/\1/p' /etc/systemd/system/prime-replay.timer 2>/dev/null)"
uv run python deploy/server_tools.py units --user "$(id -un)" --dir "$APP_DIR" --at "${at:-09:00}" --out "$tmp" >/dev/null
if ! diff -q "$tmp/prime-replay.service" /etc/systemd/system/prime-replay.service >/dev/null 2>&1 \
   || ! diff -q "$tmp/prime-replay.timer" /etc/systemd/system/prime-replay.timer >/dev/null 2>&1; then
  echo "В новой версии изменились юниты. Администратору: sudo bash $APP_DIR/deploy/04-enable-timer.sh $(id -un) $APP_DIR ${at:-09:00}"
fi
echo "Обновлено: $(git rev-parse --short "$old") → $(git rev-parse --short "$new")"

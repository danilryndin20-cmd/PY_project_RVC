#!/usr/bin/env bash
# Шаг 3. Проверка перед включением расписания. От пользователя системы, из любой папки:
#
#   bash ~/prime-monitor/deploy/03-preflight.sh --first-run 2026-12-18
#
#   --first-run ДАТА    день первого планового запуска (по умолчанию завтра)
#   --check-date ДАТА   дата для ручного отчёта (по умолчанию 2026-06-10, обычный день)
#   --skip-telegram     не отправлять проверочное сообщение и пробное оповещение о сбое
#   --skip-rehearse     не прогонять проверочные даты задания
#
# Порядок как в задании: сначала ОДИН ручной запуск с выводом в консоль, расписание — только после него.
# При неверном пароле сервер учебной базы на время блокирует адрес, поэтому после неудачи
# скрипт 30 минут отказывается обращаться к базе снова.
# Значения секретов скрипт не печатает. Успех записывается в logs/preflight.ok — его ждёт шаг 4.
set -euo pipefail
umask 077   # отчёты и журналы — только владельцу, как у юнита (UMask=0077)

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
export PATH="$HOME/.local/bin:$PATH"

FIRST_RUN="$(date -d tomorrow +%F)"
CHECK_DATE="2026-06-10"
SKIP_TG=0
SKIP_REHEARSE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --first-run) FIRST_RUN="$2"; shift 2 ;;
    --check-date) CHECK_DATE="$2"; shift 2 ;;
    --skip-telegram) SKIP_TG=1; shift ;;
    --skip-rehearse) SKIP_REHEARSE=1; shift ;;
    *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
  esac
done

step() { printf '\n== %s\n' "$1"; }
fail() { printf '\n[FAIL] %s\n' "$1" >&2; exit 1; }

if [ "$(id -u)" -eq 0 ]; then
  fail "не запускайте от root: sudo -iu <пользователь> bash $APP_DIR/deploy/03-preflight.sh"
fi
mkdir -p logs
rm -f logs/preflight.ok

step "1. Файл .env"
[ -f .env ] || fail ".env нет: bash deploy/02-install.sh, затем заполнить .env"
chmod 600 .env
[ "$(stat -c %U .env)" = "$(id -un)" ] || fail ".env принадлежит другому пользователю"
for key in PRIME_DSN TELEGRAM_TOKEN TELEGRAM_CHAT_ID; do
  grep -Eq "^${key}=.+" .env || fail "в .env пустой $key"
  echo "[OK  ] $key заполнен"
done
echo "[OK  ] права .env: $(stat -c %a .env)"

step "2. Секреты не попали в Git"
uv run python deploy/server_tools.py secrets || fail "секрет в Git: смените пароль и токен, затем вычистите историю"

step "3. План дат до защиты"
NEXT="$(uv run python - <<'PY'
from datetime import timedelta
from prime.config import load_settings
from prime import store
s = load_settings()
done = None
if s.db_path.exists():
    conn = store.connect(s.db_path)
    done = store.last_done(conn)
    conn.close()
print((done + timedelta(days=1)).isoformat() if done else s.replay_start.isoformat())
PY
)"
echo "Первый плановый запуск $FIRST_RUN обработает отчёт на $NEXT"
if ! uv run python deploy/server_tools.py plan --first-run "$FIRST_RUN" --replay-start "$NEXT"; then
  echo
  uv run python deploy/server_tools.py plan --first-run "$FIRST_RUN" | head -1 || true
  fail "поставьте в .env строку PRIME_REPLAY_START=… из строки выше (если replay уже шёл — потом prime reset-replay) и повторите"
fi

step "4. Один ручной отчёт из учебной базы ($CHECK_DATE, без Telegram)"
if [ -f logs/preflight.db-failed ] && [ -n "$(find logs/preflight.db-failed -mmin -30)" ]; then
  fail "прошлое обращение к базе не удалось меньше 30 минут назад. Проверьте PRIME_DSN и подождите: частые неудачные входы блокируют адрес"
fi
# --refresh: окно запрашивается из базы заново, даже если оно уже лежит в data/prime.sqlite.
# Без него отчёт мог бы собраться из кэша, и неверный пароль остался бы незамеченным.
set +e
uv run prime report --date "$CHECK_DATE" --refresh --no-send --print 2>&1 | tee logs/preflight-report.txt
code=${PIPESTATUS[0]}
set -e
if [ "$code" -ne 0 ] && [ "$code" -ne 3 ]; then
  touch logs/preflight.db-failed
  fail "отчёт завершился с кодом $code. Смотрите logs/prime.log. НЕ повторяйте сразу и не включайте расписание"
fi
rm -f logs/preflight.db-failed
echo "[OK  ] отчёт из базы получен (код $code), копия вывода: logs/preflight-report.txt"
if grep -q "Внешние данные получить не удалось" logs/preflight-report.txt; then
  echo "[WARN] ЦБ или МосБиржа недоступны с сервера: отчёты пойдут без курса и индекса. Проверьте выход в интернет"
fi

if [ "$SKIP_TG" -eq 0 ]; then
  step "5. Telegram: бот и чат"
  uv run prime telegram || fail "Telegram не ответил: проверьте TELEGRAM_TOKEN и TELEGRAM_CHAT_ID"
  echo "Проверьте, что в чат пришло «ПРАЙМ-мониторинг: проверка связи ✅»"

  step "5б. Оповещение о сбое (учебная база не затрагивается)"
  # Адрес базы подменяется только для этой команды: порт 1 на этом же сервере, соединение отклоняется
  # до входа, поэтому неудачного пароля нет и блокировки адреса тоже. Запуск помечен source=test.
  set +e
  PRIME_RUN_SOURCE=test PRIME_DSN="postgresql+psycopg://alert-test@127.0.0.1:1/none" \
    uv run prime report --date "$CHECK_DATE" --refresh >/dev/null 2>&1
  code=$?
  set -e
  [ "$code" -eq 1 ] || fail "ожидался код 1 (сбой), получен $code"
  echo "[OK  ] сбой изображён (код 1). В чат должно прийти «❌ prime report за … упал: OperationalError»"
fi

if [ "$SKIP_REHEARSE" -eq 0 ]; then
  step "6. Проверочные даты задания (песочница, без Telegram)"
  uv run python deploy/server_tools.py rehearse || fail "проверочные даты дали не то, что ждёт задание"
fi

{
  echo "time=$(date -Is)"
  echo "git=$(git rev-parse --short HEAD 2>/dev/null || echo нет)"
  echo "first_run=$FIRST_RUN"
  echo "next_report=$NEXT"
} > logs/preflight.ok

step "Готово"
cat <<EOF
Проверка пройдена ($APP_DIR/logs/preflight.ok). Включить расписание (администратор):
  sudo bash $APP_DIR/deploy/04-enable-timer.sh $(id -un) $APP_DIR
EOF

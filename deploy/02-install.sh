#!/usr/bin/env bash
# Шаг 2. Установка приложения. Запускается от пользователя системы (не root):
#
#   sudo -iu prime bash ~/prime-monitor/deploy/02-install.sh
#
# Ставит uv (если его нет), зависимости строго по uv.lock, создаёт .env из шаблона с правами 600
# и прогоняет тесты. Значения в .env НЕ заполняет: это делает владелец сам.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"

if [ "$(id -u)" -eq 0 ]; then
  echo "Не запускайте от root: sudo -iu <пользователь> bash $APP_DIR/deploy/02-install.sh" >&2
  exit 2
fi

export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "Ставлю uv (официальный установщик astral.sh)"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
uv --version

uv sync --locked
mkdir -p logs

if [ -f .env ]; then
  chmod 600 .env
  echo ".env уже есть, права 600"
else
  install -m 600 .env.example .env
  echo "Создан .env из шаблона (права 600). Заполните PRIME_DSN, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID."
fi

if [ -d .git ]; then
  if git ls-files --error-unmatch .env >/dev/null 2>&1; then
    echo "ОШИБКА: .env под Git. Уберите: git rm --cached .env и смените пароль и токен" >&2
    exit 1
  fi
fi

# Тесты не ходят в сеть и не трогают data/, reports/, logs/ — их безопасно гонять на сервере.
uv run python -m pytest -q

cat <<EOF

Установка прошла. Дальше:
  1) заполнить $APP_DIR/.env (nano .env) — значения не пересылайте в чаты и не коммитьте;
  2) bash $APP_DIR/deploy/03-preflight.sh --first-run <день первого планового запуска, ГГГГ-ММ-ДД>
EOF

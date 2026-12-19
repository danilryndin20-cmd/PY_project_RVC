#!/usr/bin/env bash
# Шаг 1. Подготовка сервера. Запускает администратор через sudo, один раз; повторный запуск безопасен.
#
#   sudo bash deploy/01-bootstrap.sh [пользователь]      # по умолчанию prime
#
# Что делает: ставит git, curl, sqlite3, tzdata; заводит отдельного пользователя (не root);
# даёт ему чтение журнала systemd (journalctl -u prime-replay без sudo); показывает время и синхронизацию часов.
# Секретов не касается.
set -euo pipefail

APP_USER="${1:-prime}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Нужны права администратора: sudo bash deploy/01-bootstrap.sh" >&2
  exit 2
fi
if [ "$APP_USER" = "root" ]; then
  echo "Система работает от отдельного пользователя, не от root" >&2
  exit 2
fi

if command -v apt-get >/dev/null 2>&1; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q git curl ca-certificates sqlite3 tzdata
else
  echo "apt-get не найден: поставьте git, curl, sqlite3 и tzdata средствами своего дистрибутива"
fi

if id "$APP_USER" >/dev/null 2>&1; then
  echo "Пользователь $APP_USER уже есть"
else
  if command -v adduser >/dev/null 2>&1; then
    adduser --disabled-password --gecos "" "$APP_USER"
  else
    useradd --create-home --shell /bin/bash "$APP_USER"
  fi
  echo "Создан пользователь $APP_USER (без пароля, входить через sudo -iu $APP_USER)"
fi

if getent group systemd-journal >/dev/null 2>&1; then
  usermod -aG systemd-journal "$APP_USER"
  echo "$APP_USER может читать journalctl -u prime-replay"
fi

echo
echo "Время сервера:"
timedatectl 2>/dev/null | sed -n '1,7p' || date
if [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo no)" != "yes" ]; then
  echo "ВНИМАНИЕ: часы не синхронизированы. Включите: sudo timedatectl set-ntp true"
fi

home="$(getent passwd "$APP_USER" | cut -d: -f6)"
cat <<EOF

Готово. Дальше:
  1) склонировать репозиторий от имени $APP_USER (если ещё не сделано):
       sudo -iu $APP_USER git clone <адрес репозитория> $home/prime-monitor
  2) sudo -iu $APP_USER bash $home/prime-monitor/deploy/02-install.sh
EOF

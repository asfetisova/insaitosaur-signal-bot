#!/bin/bash
# Установка на Mac: окружение Python + автозапуск через launchd.
# Запуск из папки проекта:  bash deploy/install_mac.sh
set -e
cd "$(dirname "$0")/.."
DIR="$(pwd)"
PY=python3
command -v $PY >/dev/null || { echo "Нужен Python 3.10+: https://www.python.org/downloads/macos/"; exit 1; }
$PY -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' || { echo "Нужен Python 3.10 или новее"; exit 1; }
[ -d .venv ] || $PY -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
[ -f config.yaml ] || { cp config.example.yaml config.yaml; echo "Создан config.yaml — впишите id баз Notion и чатов."; }
[ -f clusters.yaml ] || { cp clusters.example.yaml clusters.yaml; echo "Создан clusters.yaml — опишите свои кластеры и курсы."; }
[ -f .env ] || { cp .env.example .env; echo "Создан .env — впишите токены и запустите скрипт ещё раз."; open -e .env; exit 0; }

.venv/bin/python run.py check || { echo "Проверка не прошла — см. строки с ❌ выше."; exit 1; }

PLIST="$HOME/Library/LaunchAgents/local.signal-bot.plist"
mkdir -p "$HOME/Library/LaunchAgents" data
sed -e "s#__DIR__#$DIR#g" deploy/local.signal-bot.plist > "$PLIST"
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "Готово: бот запущен и будет стартовать сам после входа в систему."
echo "Лог: $DIR/data/bot.log   Остановить: launchctl unload \"$PLIST\""

#!/bin/bash
# Установка почтового агента на Raspberry Pi (запускать от root из каталога со скриптами).
# Перед запуском конфиг с секретами должен лежать в /etc/mail-agent/config.json
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

install -d -m 755 /opt/mail-agent
install -d -m 700 /etc/mail-agent
install -d -m 700 /var/lib/mail-agent

install -m 755 "$SRC_DIR/mail_agent.py" /opt/mail-agent/mail_agent.py

if [ ! -f /etc/mail-agent/config.json ]; then
    echo "ОШИБКА: нет /etc/mail-agent/config.json — загрузите конфиг с секретами перед установкой" >&2
    exit 1
fi
chmod 600 /etc/mail-agent/config.json

install -m 644 "$SRC_DIR/mail-agent.service" /etc/systemd/system/mail-agent.service
install -m 644 "$SRC_DIR/mail-agent.timer" /etc/systemd/system/mail-agent.timer
systemctl daemon-reload

echo "Установлено. Таймер пока НЕ включён."
echo "Проверка: python3 /opt/mail-agent/mail_agent.py --config /etc/mail-agent/config.json run --dry-run"
echo "Включение: systemctl enable --now mail-agent.timer"

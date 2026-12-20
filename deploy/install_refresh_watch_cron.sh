#!/usr/bin/env bash
# Cron: раз в час (в :25) проверка обновления моделей Power BI → push-мониторы Uptime Kuma.
# Запускать на DWH от root:  cd /opt/ask-pbi && ./deploy/install_refresh_watch_cron.sh
# Ключи KUMA_PUSH_URL_PBI_* — в /opt/ask-pbi/.env (см. .env.example и scripts/pbi_refresh_watch.py).
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="$PROJECT_DIR/var/refresh_watch.log"
MARK="# ask-pbi-refresh-watch"
LINE="25 * * * * cd $PROJECT_DIR && ./venv/bin/python scripts/pbi_refresh_watch.py >> $LOG 2>&1 $MARK"
mkdir -p "$PROJECT_DIR/var"
TMP="$(mktemp)"
crontab -l 2>/dev/null | grep -v "$MARK" >"$TMP" || true
echo "$LINE" >>"$TMP"
crontab "$TMP"
rm -f "$TMP"
echo "Installed:"
crontab -l | grep "$MARK" || true
echo
echo "Лог: $LOG"
echo "Проверка без отправки: ./venv/bin/python scripts/pbi_refresh_watch.py --dry-run"
echo "Снять: crontab -l | grep -v ask-pbi-refresh-watch | crontab -"

#!/bin/sh
# Перенос базы (поиски, история, скрытые продавцы) из GitHub Actions на сервер.
# Запускать ПОСЛЕ того, как монитор на GitHub выключен (LOTMON=off) и последний запуск закончился.
# Нужен DB_KEY в .env. Существующую базу не перезаписывает (FORCE=1 — перезаписать).
set -e
cd "$(dirname "$0")/.."
if [ -f data/lotmon.sqlite ] && [ "${FORCE:-0}" != "1" ]; then
  echo "data/lotmon.sqlite уже есть, ничего не делаю (FORCE=1 ./scripts/fetch-state.sh — перезаписать)"
  exit 1
fi
grep -q '^DB_KEY=.\+' .env || { echo "В .env не задан DB_KEY"; exit 1; }
mkdir -p data
DC="docker compose"; docker info >/dev/null 2>&1 || DC="sudo docker compose"
git fetch -q origin data
git show FETCH_HEAD:lotmon.enc > data/lotmon.enc
$DC run --rm --no-deps lotmon python -m lotmon decrypt /data/lotmon.enc /data/lotmon.sqlite
rm -f data/lotmon.enc
echo "База перенесена: data/lotmon.sqlite"

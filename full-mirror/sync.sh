#!/usr/bin/env bash
set -euo pipefail

# Полная синхронизация PyPI в ./data (требует много места и времени).
# Запуск:
#   ./sync.sh

cd "$(dirname "$0")"
mkdir -p data

if command -v bandersnatch >/dev/null 2>&1; then
  exec bandersnatch -c ./bandersnatch.conf mirror
fi

if command -v docker >/dev/null 2>&1; then
  echo "bandersnatch не найден локально, запускаю через Docker..."
  exec docker run --rm \
    -v "$(pwd)/bandersnatch.conf:/etc/bandersnatch.conf:ro" \
    -v "$(pwd)/data:/srv/pypi" \
    pypa/bandersnatch:latest bandersnatch mirror
fi

echo "Нужен bandersnatch или docker."
echo "Установка bandersnatch: pip install bandersnatch"
exit 1

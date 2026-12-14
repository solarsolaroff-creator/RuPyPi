# RuPyPI full mirror

Конфигурация полного зеркала PyPI на базе `bandersnatch`.

- `bandersnatch.conf` — полная копия (без фильтров)
- `bandersnatch-latest-only.conf` — только последние релизы
- `docker-compose.yml` + `nginx.conf` — запуск и раздача по HTTP
- `sync.sh` — ручная синхронизация

Полная копия PyPI занимает очень много места (терабайты).

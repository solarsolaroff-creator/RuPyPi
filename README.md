# RuPyPI

**RuPyPI** — кэширующее PyPI-зеркало/прокси для России: быстрый доступ к Python-пакетам через свой сервер с локальным кэшированием.

Репозиторий содержит:

- **`rupypi/`** (и `server.py`) — CLI и кэширующий прокси.
- **`full-mirror/`** — конфигурация полного зеркала PyPI на базе `bandersnatch`.

## Установка

```bash
pip install -e .
```

После этого доступна команда `rupypi`.

## Команды

```bash
rupypi serve --host 0.0.0.0 --port 8080   # Запустить зеркало/прокси
rupypi pip-config --host 127.0.0.1 --port 8080  # Показать настройки pip
rupypi info requests                      # Информация о пакете
rupypi versions requests                  # Список версий пакета
rupypi files requests                     # Файлы релиза
rupypi download requests --dest ./downloads  # Скачать файлы релиза
rupypi search flask --limit 20            # Поиск по именам пакетов
rupypi cache size                         # Размер локального кэша
rupypi cache list                         # Список файлов в кэше
rupypi cache clear                        # Очистить кэш
rupypi cache path                         # Путь к кэшу
rupypi doctor                             # Проверка окружения и upstream
rupypi --version                          # Версия
```

Также работает без установки:

```bash
python3 -m rupypi serve --host 0.0.0.0 --port 8080
python3 server.py serve --host 0.0.0.0 --port 8080
```

## Использование с pip

Одноразово:

```bash
pip install -i http://127.0.0.1:8080/simple/ --trusted-host 127.0.0.1 requests
```

Постоянно:

```bash
pip config set global.index-url http://127.0.0.1:8080/simple/
pip config set global.trusted-host 127.0.0.1
```

## Как это работает

- Проксирует PyPI Simple API (`/simple/<package>/`).
- Скачанные страницы пакетов и файлы (`.whl`, `.tar.gz`) сохраняются в `cache/`.
- Повторные установки идут из локального кэша.

## Полное зеркало (bandersnatch)

Если нужен полноценный зеркалируемый репозиторий, используйте конфиги из `full-mirror/`.

> Полная копия PyPI занимает очень много места (терабайты) и подходит только для сервера с большим хранилищем.

```bash
cd full-mirror
mkdir -p data
docker compose up -d
```

## Развёртывание «для России»

Для общего доступа запустите RuPyPI на сервере с доступом к PyPI (VPS), добавьте домен и HTTPS (Nginx/Caddy), затем укажите адрес зеркала пользователям как `index-url`.

## Лицензия

См. [LICENSE](./LICENSE).

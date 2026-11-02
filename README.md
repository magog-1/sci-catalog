# Sci Catalog

Система каталогизации данных научной организации — курсовой проект Маева Максима Алексеевича, группа ИД23-2. Проект предназначен для инвентаризации научных данных и поддержки Data Governance.

**Текущее ограничение:** реализован только каркас первого этапа. Пользователи, каталог, импорт, поиск, метрики, дашборды и backup/restore ещё не реализованы.

## Стек

- Python 3.11, FastAPI, Uvicorn и Jinja2;
- SQLAlchemy 2.0 (синхронный режим), PostgreSQL 15 и Alembic;
- Elasticsearch 8.18;
- Docker Compose, pytest и Ruff.

## Требования

Нужны Docker с поддержкой Compose v2 и свободные порты `8000` на компьютере, `5432` и `9200` во внутренней Docker-сети. PostgreSQL и Elasticsearch не публикуются на хост.

Проверить установку:

```bash
docker --version
docker compose version
```

## Настройка

Скопируйте файл условной локальной конфигурации:

```bash
cp .env.example .env
```

В PowerShell можно использовать `Copy-Item .env.example .env`.

Значение `POSTGRES_PASSWORD` предназначено только для локального запуска. При необходимости замените его в собственном `.env`; этот файл исключён из Git. Никакие реальные секреты в `.env.example` не добавляются.

Elasticsearch запускается в single-node режиме с лимитом памяти 1 ГБ и 512 МБ heap. `xpack.security.enabled=false` задано **только для изолированной локальной разработки** и не является рекомендацией для production.

## Запуск

```bash
docker compose up --build -d
```

Compose запускает приложение только после успешных healthchecks PostgreSQL и Elasticsearch. Затем приложение ограниченное время ожидает обе зависимости (по умолчанию 30 попыток с паузой 2 секунды), применяет миграции и запускает Uvicorn. Число попыток и пауза настраиваются через `APP_DEPENDENCY_WAIT_ATTEMPTS` и `APP_DEPENDENCY_WAIT_DELAY_SECONDS`.

После запуска доступны:

- стартовая страница: <http://localhost:8000/>;
- liveness: <http://localhost:8000/health/live>;
- readiness: <http://localhost:8000/health/ready>.

`/health/ready` возвращает `200 OK` только после реальных запросов к PostgreSQL и Elasticsearch. Если хотя бы одна зависимость недоступна, возвращаются `503 Service Unavailable` и статус каждой проверки без внутренних сообщений об ошибках.

Проверка из терминала:

```bash
curl --fail http://localhost:8000/health/live
curl --fail http://localhost:8000/health/ready
```

Состояние контейнеров и журналы:

```bash
docker compose ps
docker compose logs app
```

## Миграции

Миграции применяются автоматически при старте приложения. Их также можно применить повторно вручную:

```bash
docker compose exec app alembic upgrade head
```

Первая миграция пустая: бизнес-таблицы на этом этапе не создаются. Ручной SQL не требуется.

## Тесты и Ruff

В контейнере приложения:

```bash
docker compose exec app pytest
docker compose exec app ruff check app tests
```

Unit-тесты не требуют работающих PostgreSQL и Elasticsearch: соединения заменяются тестовыми двойниками. Для локального запуска вне Docker используйте Python 3.11+:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
pytest
ruff check app tests
```

В Windows активация виртуального окружения в PowerShell: `.venv\Scripts\Activate.ps1`.

Базовый workflow GitHub Actions находится в `.github/workflows/tests.yml` и запускает Ruff и unit-тесты на Python 3.11.

## Проверка восстановления readiness

При работающем приложении остановите PostgreSQL:

```bash
docker compose stop db
curl http://localhost:8000/health/ready
```

Ожидается HTTP `503` и `"postgresql":"unavailable"`. Запустите сервис снова:

```bash
docker compose start db
```

После восстановления healthcheck PostgreSQL повторите запрос к `/health/ready`; ожидается HTTP `200` и статус `ok` для обеих зависимостей.

## Остановка и удаление данных

Остановить контейнеры без удаления именованных volumes:

```bash
docker compose down
```

**Внимание:** следующая команда безвозвратно удаляет volumes с данными PostgreSQL, Elasticsearch и файлового хранилища:

```bash
docker compose down -v
```

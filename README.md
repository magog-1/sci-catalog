# SciCatalog

Система каталогизации данных научной организации — курсовой проект Маева Максима Алексеевича, группа ИД23-2.

**Текущее состояние:** реализованы учётные записи, вход/выход, четыре роли, административное управление пользователями, CSRF и журнал аудита. Каталог, файлы, импорт, поиск, метрики и backup/restore не реализованы и будут добавлены отдельными этапами.

## Стек

- Python 3.11, FastAPI, Uvicorn и Jinja2;
- SQLAlchemy 2.0 (синхронный режим), PostgreSQL 15 и Alembic;
- Elasticsearch 8.18 для последующих этапов поиска;
- bcrypt, подписанные session cookie и CSRF;
- Docker Compose, pytest и Ruff.

## Требования

Нужны Docker с Compose v2 и свободный порт `8000` на компьютере. PostgreSQL и Elasticsearch доступны только во внутренней Docker-сети.

```bash
docker --version
docker compose version
```

## Настройка

Скопируйте пример конфигурации:

```bash
cp .env.example .env
```

В PowerShell: `Copy-Item .env.example .env`.

Задайте в `.env` случайный `APP_SESSION_SECRET_KEY` длиной не менее 32 символов. Сгенерировать значение можно командой:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Не используйте показанное в документации или тестах значение как рабочий секрет. Файл `.env` исключён из Git.

Переменные этапа:

- `APP_SESSION_SECRET_KEY` — обязательный секрет подписи сессий;
- `APP_SESSION_SECURE_COOKIE=false` — атрибут `Secure` у session cookie;
- `APP_SESSION_MAX_AGE_SECONDS=28800` — срок сессии в секундах;
- `POSTGRES_*` и `ELASTICSEARCH_*` — подключение к инфраструктуре.

Для HTTP в локальной разработке оставьте `APP_SESSION_SECURE_COOKIE=false`. При запуске за HTTPS обязательно установите `APP_SESSION_SECURE_COOKIE=true`; cookie всегда имеет `HttpOnly` и `SameSite=Lax`.

`xpack.security.enabled=false` у Elasticsearch предназначено только для изолированной локальной разработки.

## Запуск и миграции

```bash
docker compose up --build -d
docker compose exec app alembic upgrade head
```

Миграции также автоматически применяются при старте приложения. Ручной SQL для создания таблиц не требуется.

Проверки состояния:

```bash
curl --fail http://localhost:8000/health/live
curl --fail http://localhost:8000/health/ready
```

`/health/ready` возвращает `200 OK` только при доступных PostgreSQL и Elasticsearch, иначе — `503 Service Unavailable` без внутренних сообщений ошибок.

## Первый администратор

После применения миграций запустите интерактивную команду:

```bash
docker compose exec app python -m scripts.create_admin
```

Команда скрыто запрашивает пароль и подтверждение. Минимальная длина — 12 символов. Повторный запуск с существующим логином завершается без изменения данных.

Допускаются явные переменные окружения `ADMIN_USERNAME`, `ADMIN_FULL_NAME` и `ADMIN_PASSWORD`; пароль нельзя передавать аргументом командной строки. Не записывайте реальные значения в README, Git или журнал.

## Тестовые пользователи для разработки

Для явного создания пользователей `owner`, `steward` и `auditor` выполните:

```bash
docker compose exec app python -m scripts.create_demo_users
```

Команда отдельно и скрыто запрашивает пароль каждой роли. Универсального или заранее заданного пароля нет. Существующие учётные записи пропускаются. Также поддерживаются `DEMO_OWNER_PASSWORD`, `DEMO_STEWARD_PASSWORD` и `DEMO_AUDITOR_PASSWORD` для явно управляемого dev-окружения.

После этого откройте <http://localhost:8000/login> и войдите под нужной учётной записью.

## Роли и страницы

- `owner` и `steward`: обзор, сведения о своей учётной записи и «Об авторе»;
- `admin`: те же страницы, управление пользователями и аудит;
- `auditor`: обзор, учётная запись, «Об авторе» и аудит только для чтения;
- неактивный пользователь не может войти, а его существующая сессия теряет доступ при следующем запросе.

Управление пользователями находится по адресу `/admin/users`, аудит — `/admin/audit`. Последнего активного администратора нельзя деактивировать или лишить роли admin. Все изменяющие HTML-формы используют POST и CSRF; выход выполняется только через POST.

## Тесты и Ruff

```bash
docker compose exec app pytest
docker compose exec app ruff check app tests scripts
```

Интеграционные тесты создают отдельную временную базу с уникальным именем, применяют к ней миграции и удаляют её после завершения. Демонстрационная база не очищается и не изменяется. Пользователь PostgreSQL должен иметь право `CREATE DATABASE`; пользователь, созданный Docker Compose, имеет его по умолчанию.

GitHub Actions запускает PostgreSQL 15, Ruff и тот же набор тестов на Python 3.11.

## Журналы и остановка

```bash
docker compose ps
docker compose logs app
docker compose down
```

Не логируйте пароли, session cookie и секрет подписи. Журнал аудита доступен только admin/auditor и не содержит операций редактирования или удаления.

**Внимание:** `docker compose down -v` безвозвратно удаляет volumes с данными PostgreSQL, Elasticsearch и файлового хранилища. Используйте её только для заведомо ненужных локальных данных.

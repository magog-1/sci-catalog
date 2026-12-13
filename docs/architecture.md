# Архитектура и база данных

## 1. Архитектурный принцип

Проект реализуется как модульное монолитное веб-приложение с серверным рендерингом. Это сознательное ограничение объёма курсовой: один процесс приложения, понятные транзакции, простой запуск и достаточная для портфолио декомпозиция по предметным модулям.

### Компоненты

- **FastAPI, sync** — HTTP-маршруты, зависимости, проверки ролей и обработка ошибок.
- **SQLAlchemy 2.0 sync + Alembic** — модели, транзакции и миграции.
- **PostgreSQL 15+** — единственный источник истины для метаданных, пользователей, метрик, аудита и backup-реестра.
- **Elasticsearch 8+** — поиск, фильтры, сортировка по релевантности и агрегации.
- **Jinja2** — HTML-страницы.
- **Chart.js** — визуализация сохранённых метрик.
- **Файловое хранилище в Docker volume** — зашифрованные файлы.
- **Локальный каталог backup в Docker volume** — архивы и manifest-файлы.

Фоновые очереди и дополнительные сервисы не используются. Длительные операции выполняются синхронно в рамках управляемого задания с сохранением статуса; их размер ограничивается настройками демонстрации. Архивирование по retention запускает небольшой in-process scheduler на стандартных средствах Python: первый проход после старта, затем с настраиваемым интервалом и корректной остановкой при shutdown. Неблокирующая блокировка исключает параллельные проходы внутри app-процесса. Для нескольких реплик потребуется отдельная координация вне текущего scope.

## 2. Потоки данных

### Создание или импорт объекта

1. Проверить роль, CSRF и входные данные.
2. Вычислить SHA-256 исходного содержимого.
3. Оценить сжимаемость и сохранить `compressed_size_bytes`.
4. Зашифровать файл AES-256-GCM со случайным nonce.
5. В одной транзакции создать объект и связанные записи PostgreSQL.
6. После успешного commit обновить Elasticsearch.
7. Запустить применимые правила качества и поиск дубликатов.
8. Записать действие в аудит.

Если сохранение файла или транзакция завершились ошибкой, выполняется компенсирующая очистка частично созданного файла. Ошибка индексации не откатывает уже сохранённый объект, но фиксируется; полная переиндексация восстанавливает согласованность.

### Поиск

1. Валидировать параметры запроса.
2. Выполнить запрос к Elasticsearch.
3. При необходимости получить актуальные права и служебные признаки из PostgreSQL.
4. Отобразить результаты и агрегации.

### Retention и запросы владельца

1. UI-список и runner используют общий фильтр `active`, `retention_until IS NOT NULL`, `retention_until < текущая дата UTC`.
2. Автоматический проход и admin POST «Применить правила retention сейчас» вызывают один runner. Для каждого объекта используется существующая архивация с отдельной транзакцией, затем Elasticsearch синхронизируется после commit.
3. Runner пропускает проход при активном backup/restore, возвращает фактические количества кандидатов, архивирований и ошибок и записывает системный или admin-аудит. Автоматическое удаление отсутствует.
4. Owner создаёт запрос `create → pending`; создание не меняет объект. Owner может отменить собственный pending-запрос.
5. Steward/admin выполняет `review`: approve archive вызывает существующую архивацию в одной транзакции с решением; approve delete использует существующие проверки, quarantine и tombstone, а атомарный commit связывает решение и удаление. При ошибке БД файл возвращается из карантина.
6. Reject требует комментария и не меняет объект. Завершённый запрос нельзя повторно рассмотреть или отменить. Все изменения объектов синхронизируют Elasticsearch после commit.

### Скачивание

1. Проверить доступ и статус объекта.
2. Прочитать зашифрованный файл.
3. Расшифровать AES-GCM с проверкой authenticity tag.
4. Отдать исходное имя и MIME-тип.
5. Записать `AccessEvent` и обновить `last_access_at`.

### Backup/restore

- backup содержит `manifest.json`, дамп PostgreSQL и файлы;
- manifest содержит тип, время, родительский backup, SHA-256 компонентов и версию формата;
- incremental ссылается на предыдущий backup;
- восстановление incremental требует цепочку до последнего full;
- при восстановлении применяется дамп выбранной точки, затем файлы полного архива и изменения всех звеньев цепочки в порядке создания;
- после восстановления Elasticsearch перестраивается с нуля.

## 3. Общие правила схемы

- Первичные ключи предметных сущностей — UUID.
- Журнальные таблицы могут использовать `BIGINT` identity.
- Временные метки — `TIMESTAMPTZ`, по умолчанию UTC.
- Деньги и коэффициенты — `NUMERIC`, не float.
- Размеры файлов — `BIGINT`.
- Хеши SHA-256 — строка из 64 шестнадцатеричных символов в нижнем регистре.
- Списки авторов и тегов — `JSONB`.
- Внешние ключи имеют явные правила `ON DELETE`; физическое удаление предметных записей сведено к минимуму.
- Все служебные пути в БД относительные, без зависимости от абсолютного пути контейнера.

## 4. Таблицы

### 4.1. `users`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Пользователь |
| `username` | VARCHAR(80), unique, not null | Логин |
| `password_hash` | TEXT, not null | bcrypt |
| `full_name` | VARCHAR(200), not null | Отображаемое имя |
| `role` | ENUM, not null | `owner`, `steward`, `admin`, `auditor` |
| `is_active` | BOOLEAN, not null | Возможность входа |
| `created_at`, `updated_at` | TIMESTAMPTZ | Служебные даты |
| `last_login_at` | TIMESTAMPTZ, null | Последний вход |

### 4.2. `departments`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Отдел |
| `name` | VARCHAR(150), unique | Название |
| `description` | TEXT | Описание |
| `is_active` | BOOLEAN | Использование в новых объектах |
| `created_at` | TIMESTAMPTZ | Создание |

### 4.3. `categories`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Категория |
| `name` | VARCHAR(150), unique | Название |
| `description` | TEXT | Описание |
| `half_life_years` | NUMERIC(8,3) | Период полураспада актуальности |
| `retention_days` | INTEGER, null | Срок хранения по умолчанию |
| `is_active` | BOOLEAN | Использование в новых объектах |
| `created_at` | TIMESTAMPTZ | Создание |

Ограничения: `half_life_years > 0`, `retention_days > 0` при наличии.

### 4.4. `data_objects`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Объект |
| `title` | VARCHAR(500), not null | Название |
| `description` | TEXT | Описание |
| `object_type` | ENUM | `preprint`, `article`, `report`, `presentation`, `dataset`, `other` |
| `department_id` | UUID FK | Отдел |
| `category_id` | UUID FK | Категория |
| `owner_id` | UUID FK | Владелец |
| `source_type` | ENUM | `upload`, `arxiv`, `openalex` |
| `external_id` | VARCHAR(255), null | Внешний идентификатор с версией, если применимо |
| `doi` | VARCHAR(255), null | Исходный DOI |
| `normalized_doi` | VARCHAR(255), null, indexed | Нормализованный DOI |
| `source_url` | TEXT, null | Источник |
| `publication_date` | DATE, null | Дата содержимого |
| `language` | VARCHAR(20), null | Язык |
| `authors` | JSONB | Массив авторов |
| `tags` | JSONB | Массив тегов |
| `original_filename` | VARCHAR(500) | Исходное имя |
| `stored_path` | TEXT, null | Относительный путь зашифрованного файла |
| `mime_type` | VARCHAR(150) | MIME |
| `size_bytes` | BIGINT | Исходный размер |
| `compressed_size_bytes` | BIGINT, null | Оценка после сжатия |
| `sha256` | CHAR(64), null, indexed | Хеш исходного содержимого; null без файла |
| `source_metadata` | JSONB | Внешние идентификаторы arXiv/OpenAlex и сведения о location |
| `encryption_nonce` | BYTEA, null | Уникальный nonce AES-GCM |
| `status` | ENUM, indexed | `active`, `archived`, `deleted` |
| `version_group_id` | UUID, indexed | Группа версий |
| `version_number` | INTEGER | Номер, начиная с 1 |
| `is_current` | BOOLEAN | Текущая версия |
| `derived_from_id` | UUID FK self, null | Исходный объект производной |
| `is_redundant` | BOOLEAN, not null, default false | Явное решение steward/admin об избыточности |
| `retention_until` | DATE, null | Срок хранения |
| `last_access_at` | TIMESTAMPTZ, null | Последнее обращение |
| `created_at`, `updated_at` | TIMESTAMPTZ | Создание/изменение |
| `archived_at`, `deleted_at` | TIMESTAMPTZ, null | Жизненный цикл |

Ключевые ограничения:

- `size_bytes >= 0`;
- `version_number >= 1`;
- не более одного `is_current=true` на `version_group_id` — частичный уникальный индекс;
- `derived_from_id != id`;
- для `active` обязательны владелец, отдел и категория; ручная загрузка требует файл, а импортированный объект может содержать внешний идентификатор без файла;
- для `deleted` `stored_path` очищается после удаления файла;
- уникальность импорта: `(source_type, external_id)` только для внешних источников;
- циклы `derived_from_id` проверяются в сервисном слое.

### 4.5. `duplicate_links`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Пара-кандидат |
| `object_id` | UUID FK | Первый объект |
| `candidate_id` | UUID FK | Второй объект |
| `match_type` | ENUM | `sha256`, `doi`, `fuzzy_title` |
| `score` | NUMERIC(5,4) | 1.0 для точного совпадения, иначе сходство |
| `status` | ENUM | `detected`, `confirmed`, `rejected` |
| `golden_record_id` | UUID FK, null | Основная запись |
| `reviewed_by` | UUID FK users, null | Проверивший |
| `reviewed_at` | TIMESTAMPTZ, null | Время решения |
| `created_at` | TIMESTAMPTZ | Обнаружение |

Ограничения: объекты различны; каноническая пара упорядочивается по UUID; уникальность `(object_id, candidate_id, match_type)`; golden record должен принадлежать паре и быть выбран при подтверждении.

### 4.6. `audit_logs`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | BIGINT PK | Запись |
| `user_id` | UUID FK, null | Системная операция допускает null |
| `action` | VARCHAR(100), indexed | Действие |
| `entity_type` | VARCHAR(80), indexed | Тип сущности |
| `entity_id` | VARCHAR(64), null | Идентификатор |
| `details` | JSONB | Безопасные детали |
| `ip_address` | VARCHAR(64), null | IP |
| `created_at` | TIMESTAMPTZ, indexed | Время |

Таблица append-only на уровне приложения; update/delete-маршруты отсутствуют.

### 4.7. `access_events`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | BIGINT PK | Событие |
| `object_id` | UUID FK | Объект |
| `user_id` | UUID FK, null | Пользователь |
| `event_type` | ENUM | `view`, `download` |
| `ip_address` | VARCHAR(64), null | IP |
| `created_at` | TIMESTAMPTZ, indexed | Время |

### 4.8. `quality_rules`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Правило |
| `code` | VARCHAR(80), unique | Стабильный код |
| `name` | VARCHAR(200) | Название |
| `description` | TEXT | Смысл |
| `rule_type` | ENUM | Поддерживаемый тип проверки |
| `config` | JSONB | Параметры без исполняемого кода |
| `is_active` | BOOLEAN | Использование |
| `created_at`, `updated_at` | TIMESTAMPTZ | Служебные даты |

Не хранить Python/SQL-выражения для исполнения. Каждый `rule_type` реализуется явным проверенным обработчиком.

### 4.9. `quality_results`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Результат |
| `object_id` | UUID FK, indexed | Объект |
| `rule_id` | UUID FK, indexed | Правило |
| `status` | ENUM | `pass`, `fail` |
| `details` | TEXT, null | Причина |
| `checked_at` | TIMESTAMPTZ, indexed | Время |

История не перезаписывается. Для расчётов используется последний результат каждой пары объект–правило.

### 4.10. `metric_snapshots`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Снимок |
| `scope_type` | ENUM | `system`, `department` |
| `scope_id` | UUID, null | Отдел или null для системы |
| `period_start`, `period_end` | TIMESTAMPTZ | Границы наблюдения |
| `calculated_at` | TIMESTAMPTZ | Расчёт |
| `metrics` | JSONB | Сырые и нормированные значения |
| `parameters` | JSONB | Все применённые параметры |

JSONB используется для гибкого снимка; расчётная спецификация фиксирует обязательные ключи и их версии.

### 4.11. `backups`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Backup |
| `backup_type` | ENUM | `full`, `incremental` |
| `parent_id` | UUID FK self, null | Предыдущий backup цепочки |
| `status` | ENUM | `in_progress`, `completed`, `failed`, `restoring`, `restored` |
| `archive_path` | TEXT | Относительный путь |
| `size_bytes` | BIGINT | Размер архива |
| `sha256` | CHAR(64) | Хеш архива |
| `format_version` | INTEGER | Версия manifest |
| `created_by` | UUID FK users | Администратор |
| `created_at`, `completed_at` | TIMESTAMPTZ | Создание |
| `restored_at` | TIMESTAMPTZ, null | Восстановление |
| `error_message` | TEXT, null | Безопасная ошибка |

### 4.12. `lineage_events`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Событие |
| `source_object_id` | UUID FK, null | Источник |
| `target_object_id` | UUID FK, null | Результат |
| `event_type` | ENUM | `imported`, `versioned`, `derived`, `transformed` |
| `description` | TEXT | Описание |
| `actor_id` | UUID FK users, null | Инициатор |
| `created_at` | TIMESTAMPTZ | Время |

### 4.13. `metadata_schemas`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Схема |
| `name` | VARCHAR(150) | Название |
| `version` | INTEGER | Версия |
| `schema` | JSONB | Обязательные поля и ограничения |
| `is_active` | BOOLEAN | Активность |
| `created_at` | TIMESTAMPTZ | Создание |

Уникальность `(name, version)`. Базовая реализация использует одну активную схему для обязательных метаданных.

### 4.14. `import_jobs`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Задание |
| `source_type` | ENUM | `arxiv`, `openalex` |
| `status` | ENUM | `pending`, `running`, `completed`, `completed_with_errors`, `failed` |
| `parameters` | JSONB | Запрос и лимиты |
| `total_count`, `success_count`, `skipped_count`, `error_count` | INTEGER | Результат |
| `error_details` | JSONB | Ограниченный список ошибок |
| `created_by` | UUID FK users | Инициатор |
| `created_at`, `started_at`, `finished_at` | TIMESTAMPTZ | Жизненный цикл |

### 4.15. `system_settings`

| Поле | Тип | Назначение |
|---|---|---|
| `key` | VARCHAR(100) PK | Настройка |
| `value` | JSONB | Значение |
| `updated_by` | UUID FK users, null | Изменивший |
| `updated_at` | TIMESTAMPTZ | Время |

Хранит только нечувствительные параметры: пределы, PUE, стоимость, мощность, пороги. Пароли и ключи запрещены.

### 4.16. `lifecycle_requests`

| Поле | Тип | Назначение |
|---|---|---|
| `id` | UUID PK | Запрос |
| `object_id` | UUID FK data_objects, indexed | Объект запроса |
| `requested_by` | UUID FK users, indexed | Owner-инициатор |
| `request_type` | ENUM | `archive`, `delete` |
| `reason` | TEXT, not null | Обоснование от 1 до 2000 символов после trim |
| `status` | ENUM, indexed | `pending`, `approved`, `rejected`, `cancelled` |
| `reviewed_by` | UUID FK users, null | Steward/admin reviewer |
| `review_comment` | TEXT, null | До 2000 символов; обязателен при reject |
| `created_at` | TIMESTAMPTZ, indexed | Создание |
| `reviewed_at` | TIMESTAMPTZ, null | Решение |

FK имеют `ON DELETE RESTRICT`. Частичный уникальный индекс допускает только один pending-запрос на объект. CHECK-ограничения контролируют длину текста и согласованность статуса, reviewer, комментария и времени решения. Владелец, активность объекта и права reviewer повторно проверяются сервисом при операции.

## 5. Связи и целостность

- пользователь владеет многими объектами;
- отдел и категория группируют объекты;
- объект имеет версии через группу и производные через self-FK;
- дубликат всегда связывает два разных объекта;
- качество хранится как история результатов;
- метрики не изменяют прошлые снимки;
- backup-цепочка не может содержать циклы;
- удаление пользователя заменяется деактивацией, чтобы сохранить владение и аудит;
- удаление отдела/категории заменяется деактивацией;
- физическое удаление `data_objects` не используется: остаётся tombstone;
- `access_events` и `audit_logs` индексируются по времени и объекту/сущности.

## 6. Elasticsearch

Индекс `data_objects` содержит только необходимые метаданные:

- идентификатор, название, описание;
- авторы, теги, DOI, внешний идентификатор;
- отдел, категория, тип, владелец;
- статус, даты, размер;
- признаки текущей версии, «тёмного» объекта и истёкшего retention.

Зашифрованное содержимое, nonce, ключи и пароли в индекс не попадают. Имя индекса содержит версию схемы; полная переиндексация создаёт новый индекс и переключает alias после успеха.

## 7. Структура репозитория

```text
project-root/
├── .github/
│   └── workflows/tests.yml
├── app/
│   ├── main.py
│   ├── config.py
│   ├── database.py
│   ├── security.py
│   ├── models/
│   ├── schemas/
│   ├── routes/
│   ├── services/
│   │   ├── catalog/
│   │   ├── imports/
│   │   ├── search/
│   │   ├── governance/
│   │   ├── metrics/
│   │   └── backups/
│   ├── templates/
│   └── static/
├── alembic/
├── scripts/
│   ├── create_admin.py
│   ├── import_demo.py
│   ├── reindex.py
│   └── emergency_restore.py
├── tests/
│   ├── unit/
│   └── integration/
├── docs/
│   ├── requirements.md
│   ├── architecture.md
│   ├── metrics.md
│   ├── data-dictionary.md
│   ├── demo.md
│   └── decisions.md
├── storage/              # локально, в Git не входит
├── backups/              # локально, в Git не входит
├── .env.example
├── .gitignore
├── docker-compose.yml
├── Dockerfile
├── pyproject.toml
├── AGENTS.md
└── README.md
```

Структура является ориентиром, а не требованием создавать пустые каталоги заранее. Модули появляются вместе с реальной функциональностью.

## 8. Архитектурные ограничения для реализации

- не добавлять новый инфраструктурный контейнер без отдельного согласования;
- не смешивать SQL-запросы и HTML-шаблоны;
- бизнес-правила размещать в services, а не в маршрутах;
- маршруты отвечают за ввод, вызов сервиса и ответ;
- не использовать Elasticsearch как источник данных для восстановления;
- не хранить открытые файлы рядом с зашифрованными после завершения операции;
- не запускать внешние команды с конкатенированным пользовательским вводом;
- не создавать универсальный фреймворк правил или плагинов;
- не вводить асинхронность ради единообразия: выбран sync-стек.

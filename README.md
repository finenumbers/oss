# Finenumbers OSS Platform

Модульная платформа управления и мониторинга телефонной сети провайдера Finenumbers (справочники нумерации Минцифры, GeoIP ГРЧЦ, read-only мониторинг оборудования и регистраций Satel RTU MTT 2.2).

## Продакшн-деплой через Portainer (GHCR `linux/amd64`)

Готовые образы публикуются в GitHub Container Registry при каждом релизе (только `linux/amd64`):
- `ghcr.io/finenumbers/oss-backend:latest` (API + фоновый worker)
- `ghcr.io/finenumbers/oss-web:latest` (Nginx + SPA)

Имена контейнеров в деплое:
- `finenumbers-oss-postgres`
- `finenumbers-oss-spool-init` (одноразовая инициализация прав `oss_cdr_spool`)
- `finenumbers-oss-backend`
- `finenumbers-oss-worker`
- `finenumbers-oss-ftp`
- `finenumbers-oss-web`

Подробная инструкция по развёртыванию в Portainer, настройке Nginx Proxy Manager и автоматическому редеплою через **Stack Webhook** (`PORTAINER_STACK_WEBHOOK_URL`): **[docs/deploy-portainer.md](docs/deploy-portainer.md)**.

## Локальный запуск в Docker

```bash
cp .env.example .env   # опционально, все дефолты уже настроены
docker compose up -d --build
```

Интерфейс доступен на `http://localhost:8080`.

## Проверка и тесты

```bash
make ps             # статус всех сервисов (db, backend, worker, ftp, web)
make test           # non-root pytest-тесты бэкенда на изолированной БД finenumbers_oss_test
make test-frontend  # typecheck, Vitest и сборка фронтенда в Docker
make check          # проверка healthchecks, non-root UID, nginx -t и /api/health
make logs           # логи сервисов
```

Режим разработки с hot-reload для backend и локальным портом PostgreSQL:
```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

## Подключение нового изолированного блока данных

Каждый блок данных хранится в `backend/blocks/<block_id>/` и работает со своей схемой PostgreSQL `block_<block_id>`:

```text
backend/blocks/<block_id>/
├── __init__.py       # экспортирует BLOCK / BLOCKS и GROUP_SETTINGS
├── block.py          # описание колонок, сортировки, действий тулбара и сборщика
├── collector.py      # (опционально) фоновая синхронизация данных
└── migrations/
    └── 001_init.sql  # DDL таблиц и индексов
```

После обновления данных сборщиком `bump_block_version()` инкрементирует `core.block_state.data_version` и отправляет `PostgreSQL NOTIFY`, который через SSE мягко обновляет открытую таблицу в браузере.

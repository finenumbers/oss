# Деплой Finenumbers OSS через Portainer и автоматический редеплой по Webhook

## Архитектура стека (`docker-compose.portainer.yml`)

Стек полностью самодостаточен (без bind-монтирования файлов с хоста) и использует готовые `linux/amd64`-образы из GitHub Container Registry:

| Сервис | Имя контейнера | Образ | Пользователь / особенности | Сети |
|---|---|---|---|---|
| `db` | `finenumbers-oss-postgres` | `postgres:16-alpine` | `postgres`, healthcheck `pg_isready`, `no-new-privileges` | `oss_internal` |
| `spool-init` | `finenumbers-oss-spool-init` | `ghcr.io/finenumbers/oss-backend:latest` | one-shot (`user: 0:0`, `restart: "no"`), переводит том `oss_cdr_spool` на `10001:10001` | `oss_internal` |
| `backend` | `finenumbers-oss-backend` | `ghcr.io/finenumbers/oss-backend:latest` | non-root `oss` (`10001:10001`), healthcheck `/api/health`, `no-new-privileges` | `oss_internal` |
| `worker` | `finenumbers-oss-worker` | `ghcr.io/finenumbers/oss-backend:latest` | non-root `oss` (`10001:10001`), heartbeat `/tmp/oss_worker_heartbeat`, `no-new-privileges` | `oss_internal` |
| `ftp` | `finenumbers-oss-ftp` | `ghcr.io/finenumbers/oss-backend:latest` | non-root `oss` (`10001:10001`), healthcheck FTP `220`, `no-new-privileges` | `oss_internal` (+ порты `2233`, `30000–30019`) |
| `web` | `finenumbers-oss-web` | `ghcr.io/finenumbers/oss-web:latest` | non-root `nginx` (`101:101`), порт `80` через `sysctls: net.ipv4.ip_unprivileged_port_start=80`, `no-new-privileges` | `oss_internal`, `proxy` |

Ключевые эксплуатационные детали:
- PostgreSQL, API и worker изолированы во внутренней сети `oss_internal` и не публикуют портов на хост. К внешней сети `proxy` (Nginx Proxy Manager) подключён только `finenumbers-oss-web`.
- Контейнер `web` работает под непривилегированным пользователем `nginx` (`UID 101`), но продолжает слушать порт `80` за счёт `sysctls: net.ipv4.ip_unprivileged_port_start=80` — поэтому `Forward Port: 80` в Nginx Proxy Manager менять не нужно.
- При старте или обновлении стека одноразовый контейнер `spool-init` гарантирует права `10001:10001` на томе `oss_cdr_spool`, после чего запускаются `worker` и `ftp` (`condition: service_completed_successfully`).
- Для всех 5 постоянно работающих сервисов настроены `healthcheck` и лимиты CPU/RAM (`deploy.resources.limits`), которые при необходимости можно переопределить через переменные окружения `OSS_*_CPUS` и `OSS_*_MEMORY` (см. [`portainer.env.example`](../portainer.env.example)).
- Для приёма CDR-файлов от РТУ 2.2 контейнер `finenumbers-oss-ftp` публикует напрямую на хост управляющий порт `2233/tcp` и пассивный диапазон `30000–30019/tcp` (обычный FTP, режим `PASV`); для корректного ответа `PASV` задайте переменную окружения `OSS_FTP_PUBLIC_HOST` (домен или внешний IPv4 сервера) и ограничьте доступ на файрволе хоста IP-адресом софтсвитча РТУ.

---

## 1. Создание стека в Portainer

1. Убедитесь, что внешняя Docker-сеть `proxy` уже существует (используется Nginx Proxy Manager):
   ```bash
   docker network inspect proxy >/dev/null 2>&1 || docker network create proxy
   ```
2. В Portainer откройте **Stacks → Add stack**:
   - **Name:** `oss`
   - **Build method:** `Repository`
   - **Repository URL:** `https://github.com/finenumbers/oss`
   - **Repository reference:** `refs/heads/main`
   - **Compose path:** `docker-compose.portainer.yml`
   - **GitOps updates:** включите **Automatic updates → Mechanism: Webhook** (или скопируйте URL Stack Webhook после создания стека).
3. В разделе **Environment variables** добавьте переменные из [`portainer.env.example`](../portainer.env.example):
   - **Обязательно:** `POSTGRES_PASSWORD` (сильный случайный пароль).
   - **Рекомендуется:** `OSS_SETTINGS_ENCRYPTION_KEY` (ключ шифрования хранимых секретов РТУ / ГРЧЦ / DaData в БД; сгенерировать можно командой ниже и сохранить резервную копию).
   ```bash
   docker exec finenumbers-oss-backend python -m app.core.secrets_crypto generate-key
   ```
   - **Опционально (производительность):** `OSS_STATS_CACHE_TTL_SECONDS=15.0` управляет коротким кэшем агрегатов/итогов по месяцам (инвалидируется автоматически при росте `data_version`), `OSS_*_CPUS` / `OSS_*_MEMORY` задают лимиты контейнеров, а `OSS_DB_SHM_SIZE` и `OSS_PG_*` (`shared_buffers`, `effective_cache_size`, `work_mem`, `maintenance_work_mem`, `max_wal_size`, `random_page_cost`, `idle_in_transaction_session_timeout`, `log_min_duration_statement`) позволяют настроить PostgreSQL 16 под доступную RAM сервера (для серверов с 16+ ГБ ОЗУ рекомендуется `OSS_DB_MEMORY=4g`, `OSS_PG_SHARED_BUFFERS=1GB`, `OSS_PG_EFFECTIVE_CACHE_SIZE=3GB`, `OSS_PG_MAINTENANCE_WORK_MEM=512MB`).
4. Нажмите **Deploy the stack**.

---

## 2. Настройка Nginx Proxy Manager (NPM) и HTTP/2 SSE

Создайте Proxy Host (например, `oss.example.com`):
- **Scheme:** `http`
- **Forward Hostname / IP:** `finenumbers-oss-web`
- **Forward Port:** `80`
- **Websockets Support:** включено (опционально)
- **SSL:** Let's Encrypt, Force SSL, **HTTP/2 Support**

### Почему HTTP/2 SSE работает стабильно
- Бэкенд (`/api/blocks/events`, `/api/blocks/*/events`) отправляет `Cache-Control: no-cache, no-transform` и `X-Accel-Buffering: no` и **не** отправляет запрещённый в HTTP/2 (RFC 9113) заголовок `Connection: keep-alive`.
- Внутренний Nginx контейнера `finenumbers-oss-web` отключает `gzip` и `proxy_buffering`, пробрасывает `X-Accel-Buffering: no` вверх к NPM (`proxy_pass_header X-Accel-Buffering`) и перезаписывает `X-Forwarded-Host` доверенным заголовком `Host`.
- В NPM рекомендуется добавить блок **Advanced → Custom Nginx Configuration** ниже (используются переменные NPM `$forward_scheme://$server:$port$request_uri`, чтобы `nginx -t` не падал при перезапуске контейнера `finenumbers-oss-web`), чтобы гарантировать длинные таймауты для SSE, потокового XLSX-экспорта и загрузки XLSX до 25 МБ:

```nginx
location ~ ^/api/blocks(?:/[^/]+)?/events$ {
    proxy_pass $forward_scheme://$server:$port$request_uri;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Connection "";
    gzip off;
    proxy_buffering off;
    proxy_cache off;
    chunked_transfer_encoding on;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
}

location ~ ^/api/blocks/[^/]+/export/xlsx$ {
    proxy_pass $forward_scheme://$server:$port$request_uri;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
}

location ~ ^/api/blocks/[^/]+/import/xlsx$ {
    proxy_pass $forward_scheme://$server:$port$request_uri;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Connection "";
    client_max_body_size 30m;
    proxy_read_timeout 180s;
    proxy_send_timeout 180s;
}
```

---

## 3. Сетевая безопасность: `OSS_TRUSTED_PROXIES`, `Secure`-cookie и CSRF

Бэкенд доверяет заголовкам `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto` и `X-Forwarded-Host` **только** если соединение пришло от адреса из `OSS_TRUSTED_PROXIES`:
- Это защищает rate-limiter входа и смены пароля от подделки IP, корректно выставляет флаг `Secure` на сессионную cookie (`OSS_COOKIE_SECURE=auto`, либо зафиксируйте `OSS_COOKIE_SECURE=true`, если доступ всегда идёт только по HTTPS через NPM) и обеспечивает строгую same-origin проверку (`Origin` / `Referer` / `Sec-Fetch-Site`) для всех `POST`/`PUT`/`PATCH`/`DELETE`-запросов `/api/*`.
- Значение по умолчанию (`127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7`) работает «из коробки» для любых стандартных Docker-сетей.
- **Рекомендация для продакшена с корпоративной LAN/VPN (`10.0.0.0/8` или `192.168.0.0/16`):** сузьте `OSS_TRUSTED_PROXIES` до фактических подсетей Docker-сетей `oss_internal` и `proxy`, чтобы клиенты из корпоративной сети не считались доверенными прокси:
  ```bash
  docker network inspect oss_internal proxy \
    --format '{{.Name}}: {{range .IPAM.Config}}{{.Subnet}} {{end}}'
  ```
  Например, если `oss_internal` имеет подсеть `172.18.0.0/16`, а `proxy` — `172.20.0.0/16`, задайте в Portainer:
  ```env
  OSS_TRUSTED_PROXIES=127.0.0.1/32,::1/128,172.18.0.0/16,172.20.0.0/16
  OSS_COOKIE_SECURE=true
  ```

---

## 4. Автоматический редеплой через Stack Webhook

После создания стека в Portainer:
1. В настройках стека `oss` в разделе **GitOps updates** включите **Webhook**, а также оба переключателя **Re-pull image** и **Force redeployment** (без `Force redeployment` вебхук пропускает редеплой, если `docker-compose.portainer.yml` не менялся между релизами).
2. Скопируйте выданный Portainer URL вида:
   `https://portainer.example.com/api/stacks/webhooks/<uuid>`
3. В GitHub-репозитории `finenumbers/oss` перейдите в **Settings → Secrets and variables → Actions → New repository secret**:
   - **Name:** `PORTAINER_STACK_WEBHOOK_URL`
   - **Secret:** вставленный URL вебхука Portainer.

Теперь при каждой публикации нового **GitHub Release** (или ручном запуске workflow `Release & Deploy` на `main`):
1. GitHub Actions прогоняет проверки фронтенда (`npm ci`, `typecheck`, `vitest`, `vite build`) и бэкенда (`pytest` на PostgreSQL 16).
2. Собирает и пушит `linux/amd64`-образы `ghcr.io/finenumbers/oss-backend` и `ghcr.io/finenumbers/oss-web` с тегами `:latest`, `:vX.Y.Z`, `:X.Y.Z`, `:sha-...`.
3. Вызывает `POST $PORTAINER_STACK_WEBHOOK_URL`, после чего Portainer сам скачивает свежие образы и перезапускает стек.

---

## 5. Первичный вход и настройка

1. Откройте настроенный домен в браузере — появится экран первичной настройки администратора (если `OSS_ALLOW_WEB_SETUP=true`).
2. После входа откройте настройки групп (шестерёнка в левой панели):
   - **Справочники** — укажите учётные данные `geoip.noc.gov.ru` (и опционально DaData), проверьте связь и расписание автозагрузки.
   - **Софтсвитч РТУ** — укажите URL/логин/пароль read-only учётной записи Satel RTU MTT 2.2 (SOAP v.2), проверьте связь.
   - **Трафик РТУ** — включите приём по FTP, задайте логин/пароль (и IP-адрес РТУ в белом списке), сохраните и нажмите «Проверить FTP-сервер»; затем укажите хост, порт `2233`, логин/пароль и пассивный режим `PASV` в настройках выгрузки CDR на РТУ 2.2.

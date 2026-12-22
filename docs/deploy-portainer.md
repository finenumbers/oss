# Деплой Finenumbers OSS через Portainer и автоматический редеплой по Webhook

## Архитектура стека (`docker-compose.portainer.yml`)

Стек полностью самодостаточен (без bind-монтирования файлов с хоста) и использует готовые `linux/amd64`-образы из GitHub Container Registry:

| Сервис | Имя контейнера | Образ | Сети |
|---|---|---|---|
| `db` | `finenumbers-oss-postgres` | `postgres:16-alpine` | `oss_internal` |
| `backend` | `finenumbers-oss-backend` | `ghcr.io/finenumbers/oss-backend:latest` | `oss_internal` |
| `worker` | `finenumbers-oss-worker` | `ghcr.io/finenumbers/oss-backend:latest` | `oss_internal` |
| `ftp` | `finenumbers-oss-ftp` | `ghcr.io/finenumbers/oss-backend:latest` | `oss_internal` (+ порты `2233`, `30000–30019`) |
| `web` | `finenumbers-oss-web` | `ghcr.io/finenumbers/oss-web:latest` | `oss_internal`, `proxy` |

PostgreSQL, API и worker изолированы во внутренней сети `oss_internal` и не публикуют портов на хост. К внешней сети `proxy` (Nginx Proxy Manager) подключён только `finenumbers-oss-web`. Для приёма CDR-файлов от РТУ 2.2 контейнер `finenumbers-oss-ftp` публикует напрямую на хост управляющий порт `2233/tcp` и пассивный диапазон `30000–30019/tcp` (обычный FTP, режим `PASV`); для корректного ответа `PASV` задайте переменную окружения `OSS_FTP_PUBLIC_HOST` (домен или внешний IPv4 сервера) и ограничьте доступ на файрволе хоста IP-адресом софтсвитча РТУ.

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
4. Нажмите **Deploy the stack**.

---

## 2. Настройка Nginx Proxy Manager (NPM)

Создайте Proxy Host (например, `oss.example.com`):
- **Scheme:** `http`
- **Forward Hostname / IP:** `finenumbers-oss-web`
- **Forward Port:** `80`
- **Websockets Support:** включено (опционально)
- **SSL:** Let's Encrypt, Force SSL, HTTP/2 Support

Для SSE-потоков (`/api/blocks/events`, `/api/blocks/*/events`) и потокового XLSX-экспорта (`/api/blocks/*/export/xlsx`) в **Advanced → Custom Nginx Configuration** в NPM добавьте (используя переменные NPM `$forward_scheme://$server:$port$request_uri`, чтобы `nginx -t` не падал при перезапуске контейнера `finenumbers-oss-web`):
```nginx
location ~ ^/api/blocks(?:/[^/]+)?/events$ {
    proxy_pass $forward_scheme://$server:$port$request_uri;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_cache off;
    chunked_transfer_encoding on;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
}

location ~ ^/api/blocks/[^/]+/export/xlsx$ {
    proxy_pass $forward_scheme://$server:$port$request_uri;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
}
```

---

## 3. Автоматический редеплой через Stack Webhook

После создания стека в Portainer:
1. В настройках стека `oss` в разделе **GitOps updates** включите **Webhook**, а также оба переключателя **Re-pull image** и **Force redeployment** (без `Force redeployment` вебхук пропускает редеплой, если `docker-compose.portainer.yml` не менялся между релизами).
2. Скопируйте выданный Portainer URL вида:
   `https://portainer.example.com/api/stacks/webhooks/<uuid>`
3. В GitHub-репозитории `finenumbers/oss` перейдите в **Settings → Secrets and variables → Actions → New repository secret**:
   - **Name:** `PORTAINER_STACK_WEBHOOK_URL`
   - **Secret:** вставленный URL вебхука Portainer.

Теперь при каждой публикации нового **GitHub Release** (или ручном запуске workflow `Release & Deploy` на `main`):
1. GitHub Actions прогоняет проверки фронтенда (`typecheck`, `vitest`, `vite build`) и бэкенда (`pytest` на PostgreSQL 16).
2. Собирает и пушит `linux/amd64`-образы `ghcr.io/finenumbers/oss-backend` и `ghcr.io/finenumbers/oss-web` с тегами `:latest`, `:vX.Y.Z`, `:X.Y.Z`, `:sha-...`.
3. Вызывает `POST $PORTAINER_STACK_WEBHOOK_URL`, после чего Portainer сам скачивает свежие образы и перезапускает стек.

---

## 4. Первичный вход и настройка

1. Откройте настроенный домен в браузере — появится экран первичной настройки администратора (если `OSS_ALLOW_WEB_SETUP=true`).
2. После входа откройте настройки групп (шестерёнка в левой панели):
   - **Справочники** — укажите учётные данные `geoip.noc.gov.ru` (и опционально DaData), проверьте связь и расписание автозагрузки.
   - **Софтсвитч РТУ** — укажите URL/логин/пароль read-only учётной записи Satel RTU MTT 2.2 (SOAP v.2), проверьте связь.
   - **Трафик РТУ** — включите приём по FTP, задайте логин/пароль (и IP-адрес РТУ в белом списке), сохраните и нажмите «Проверить FTP-сервер»; затем укажите хост, порт `2233`, логин/пароль и пассивный режим `PASV` в настройках выгрузки CDR на РТУ 2.2.

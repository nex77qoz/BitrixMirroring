> Для пилота `supervisor`/`imbot.v2` используйте [IMBOT_V2_MIGRATION.md](IMBOT_V2_MIGRATION.md). Ниже сохранена схема трёх процессов; периодический обход истории относится только к `BITRIX_EVENT_MODE=legacy`.

# Инструкция по развёртыванию Telegram ↔ Bitrix бота

Документ описывает развёртывание **всех серверных компонентов проекта** из одного репозитория:

- Telegram polling/webhook-процесс для двустороннего зеркалирования сообщений;
- FastAPI webhook-процесс для входящих событий Bitrix;
- monitoring dashboard для просмотра статусов сервисов, логов и управления chat mapping;
- NGINX как внешний reverse proxy;
- `systemd` unit-файлы для каждого фонового процесса.

## Что находится в репозитории

- `main.py` — основной Telegram polling/webhook-процесс. 
- `server-side/app.py` — HTTP webhook для событий Bitrix. 
- `server-side/monitor_app.py` — monitoring dashboard с Basic Auth и управлением mapping'ами. 
- `requirements.txt` — общие Python-зависимости для всех процессов. 
- `env.example` — полный пример `.env` для локального и серверного запуска. 
- `server-side/bitrix-bot.env.example` — серверный шаблон `.env` с абсолютными путями. 
- `server-side/nginx` — шаблон конфигурации NGINX для `/bitrix/bot`, `/telegram/webhook`, `/bitrix/oauth/callback` и `/monitor`.
- `server-side/bitrix-bot.service` — systemd unit для webhook-процесса. 
- `server-side/bitrix-telegram-mirror.service` — systemd unit для Telegram polling-процесса. 
- `server-side/bitrix-monitor.service` — systemd unit для monitoring dashboard. 

## Архитектура запуска

В production запускаются **три systemd-сервиса** и один reverse proxy:

1. `bitrix-telegram-mirror.service` → `python /opt/bitrix-bot/main.py`  
    Основной Telegram-бот, который работает через polling или webhook и синхронизирует Telegram ↔ Bitrix. При включённом Bitrix bridge этот же процесс поднимает внутренний HTTP endpoint на localhost.
2. `bitrix-bot.service` → `uvicorn app:app --host 127.0.0.1 --port 8081`  
   HTTP endpoint для webhook от Bitrix.
3. `bitrix-monitor.service` → `uvicorn monitor_app:app --host 127.0.0.1 --port 8082`  
   Внутренний monitoring dashboard с просмотром статусов и логов сервисов, а также управлением `chat_mappings`.
4. `nginx`  
   Принимает внешний HTTP(S)-трафик и проксирует:
   - `/bitrix/bot` → `127.0.0.1:8081`
    - `/telegram/webhook` → `127.0.0.1:8090`
   - `/bitrix/oauth/callback` → `127.0.0.1:8090` по внешнему HTTPS
   - `/monitor` → `127.0.0.1:8082`

> Важно: monitoring dashboard сам читает общий `.env` и использует ту же SQLite базу `MIRROR_STATE_DB_PATH`, что и основной mirror-сервис.

## Требования к серверу

Рекомендуемый минимальный стек:

- Ubuntu 22.04/24.04 или другой Linux с `systemd`; 
- Python 3.11+; 
- NGINX; 
- доступ в интернет для Telegram API и Bitrix24; 
- домен или поддомен для webhook Bitrix; 
- при использовании `/monitor` во внешней сети — надёжный пароль `MONITOR_PASSWORD`, HTTPS и ограничение по IP.

## Автоматическая установка (рекомендуется)

Скрипт `install.sh` выполняет полную установку со всеми мерами безопасности:

```bash
sudo bash install.sh
```

Вместе с основной установкой скрипт настроит:

- **Сервисный пользователь** `bitrix-bot` — все сервисы работают под ним, а не под `root`;
- **SSH-безопасность** — опциональное отключение пароля / запрет root-логина;
- **HTTPS** через acme.sh с TLS 1.2/1.3;
- **HTTP security headers** — HSTS, X-Content-Type-Options, X-Frame-Options и др.;
- **Rate limiting** — nginx limit_req для `/bitrix/bot` и `/monitor`;
- **IP-ограничение** для `/monitor`;
- **Fail2ban** — автоматическая блокировка IP при превышении лимитов;
- **UFW файрвол** — только порты 22, 80, 443;
- **Logrotate** — ежедневная ротация логов, хранение 7 дней;
- **Очистка БД** — автоматическое удаление записей старше 7 дней;
- **Лимит файлов** — 100 МБ на файл, 10 ГБ кэш с автоочисткой;
- **Санитизация логов** — секреты и токены не попадают в логи.

Управление:

```bash
sudo bash /opt/bitrix-bot/install.sh --update      # обновление
sudo bash /opt/bitrix-bot/install.sh --uninstall    # удаление
```

## Целевая структура на сервере

Пример размещения:

```text
/opt/bitrix-bot/
├── .venv/
├── server-side/
│   ├── app.py
│   ├── monitor_app.py
│   ├── bitrix-bot.service
│   ├── bitrix-telegram-mirror.service
│   ├── bitrix-monitor.service
│   └── nginx
├── main.py
├── requirements.txt
├── env.example
├── .env
├── mirror_state.sqlite3
└── bitrix_cursor_state.json
```

## 1. Установка системных пакетов

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip nginx
```

Если нужен HTTPS через Let's Encrypt, дополнительно:

```bash
sudo apt install -y certbot python3-certbot-nginx
```

## 2. Клонирование репозитория

```bash
sudo mkdir -p /opt/bitrix-bot
sudo chown "$USER":"$USER" /opt/bitrix-bot
cd /opt/bitrix-bot
git clone <URL_ВАШЕГО_РЕПОЗИТОРИЯ> .
```

## 3. Создание виртуального окружения и установка зависимостей

```bash
cd /opt/bitrix-bot
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## 4. Настройка переменных окружения

Создайте рабочий env-файл:

```bash
cd /opt/bitrix-bot
cp server-side/bitrix-bot.env.example .env
```

Либо используйте более полный шаблон:

```bash
cp env.example .env
```

### Минимально обязательные переменные

Заполните в `.env`:

```dotenv
TELEGRAM_BOT_TOKEN=...
BITRIX_WEBHOOK_BASE=https://YOUR_COMPANY.bitrix24.ru/rest/1/WEBHOOK_CODE
CHAT_MAPPINGS=[{"tg_chat_id": -1001234567890, "bitrix_dialog_id": "chat2941"}]
BITRIX_BOT_TOKEN=отдельный_botToken_из_регистрации_imbot_v2
```

### Переменные для bot client id в server-side/app.py

Допустимы оба имени переменной client id:

- `BITRIX_BOT_TOKEN` — отдельный токен регистрации бота v2, обязательный в режиме `fetch`. При обновлении существующей установки в режиме `legacy` можно сохранить прежний `BITRIX_BOT_CLIENT_ID`.

### Переменные для monitoring dashboard

Для `server-side/monitor_app.py` дополнительно рекомендуется задать:

```dotenv
MONITOR_USERNAME=admin
MONITOR_PASSWORD=СЛОЖНЫЙ_ПАРОЛЬ
```

- `MONITOR_PASSWORD` обязателен для нормальной работы `/monitor`;
- если пароль не задан, dashboard будет отвечать ошибкой конфигурации;
- dashboard использует `MIRROR_STATE_DB_PATH`, поэтому путь к SQLite-файлу должен быть одинаковым для mirror-сервиса и monitor-сервиса.

### Важные замечания по `.env`

- `CHAT_MAPPINGS` — рекомендуемый режим для нескольких чатов;
- если `CHAT_MAPPINGS` пуст, код перейдёт в legacy-режим и потребует:
  - `BITRIX_DIALOG_ID`;
  - `ALLOWED_TELEGRAM_CHAT_ID`;
- `MIRROR_STATE_DB_PATH` лучше сразу указывать абсолютным путём;
- `BITRIX_CURSOR_STATE_PATH` тоже лучше указывать абсолютным путём;
- для мгновенного Bitrix → Telegram bridge дополнительно задайте:

```dotenv
BITRIX_WEBHOOK_BRIDGE_ENABLED=true
MIRROR_HTTP_HOST=127.0.0.1
MIRROR_HTTP_PORT=8090
MIRROR_INTERNAL_BASE_URL=http://127.0.0.1:8090
MIRROR_INTERNAL_EVENT_PATH=/internal/bitrix/event
MIRROR_INTERNAL_WEBHOOK_SECRET=СЛОЖНЫЙ_СЕКРЕТ
```

- для перевода Telegram на webhook задайте:

```dotenv
TELEGRAM_WEBHOOK_ENABLED=true
TELEGRAM_WEBHOOK_PUBLIC_URL=https://bot.example.com
TELEGRAM_WEBHOOK_PATH=/telegram/webhook
TELEGRAM_WEBHOOK_SECRET=СЛОЖНЫЙ_СЕКРЕТ
TELEGRAM_WEBHOOK_DROP_PENDING_UPDATES=true
TELEGRAM_WEBHOOK_STRICT_VERIFY=true
```

- для server-side deployment удобно использовать значения вида:

```dotenv
MIRROR_STATE_DB_PATH=/opt/bitrix-bot/mirror_state.sqlite3
BITRIX_CURSOR_STATE_PATH=/opt/bitrix-bot/bitrix_cursor_state.json
```

## 5. Проверка ручного запуска всех сервисов

Перед настройкой `systemd` полезно проверить каждый процесс вручную.

### 5.1. Проверка Telegram mirror-процесса

```bash
cd /opt/bitrix-bot
source .venv/bin/activate
set -a
source .env
set +a
python main.py
```

Если включён `BITRIX_WEBHOOK_BRIDGE_ENABLED=true` или `TELEGRAM_WEBHOOK_ENABLED=true`, основной процесс также поднимет HTTP listener на `MIRROR_HTTP_HOST:MIRROR_HTTP_PORT`. Для локальной проверки:

```bash
curl http://127.0.0.1:8090/health
```

### 5.2. Проверка webhook-процесса

```bash
cd /opt/bitrix-bot
source .venv/bin/activate
set -a
source .env
set +a
cd server-side
uvicorn app:app --host 127.0.0.1 --port 8081
```

Проверка health endpoint:

```bash
curl http://127.0.0.1:8081/health
```

Ожидаемый ответ:

```json
{"ok":true}
```

### 5.3. Проверка monitoring dashboard

```bash
cd /opt/bitrix-bot
source .venv/bin/activate
set -a
source .env
set +a
cd server-side
uvicorn monitor_app:app --host 127.0.0.1 --port 8082
```

Проверка health endpoint:

```bash
curl http://127.0.0.1:8082/monitor/health
```

Ожидаемый ответ:

```json
{"ok":true}
```

Если `MONITOR_PASSWORD` задан, интерфейс будет доступен по адресу:

```text
http://127.0.0.1:8082/monitor
```

## 6. Настройка NGINX

В репозитории уже есть шаблон `server-side/nginx`. Скопируйте его в `/etc/nginx/sites-available/bitrix-bot` и замените домен.

Для установки без TLS используйте HTTP-конфиг. Для личного зеркалирования используйте HTTPS-конфиг ниже.

```nginx
server {
    listen 80;
    server_name bot.example.com;

    location ^~ /bitrix/oauth/callback {
        access_log off;
        error_log /dev/null emerg;
        return 404;
    }

    location /bitrix/bot {
        proxy_pass http://127.0.0.1:8081/bitrix/bot;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /monitor {
        proxy_pass http://127.0.0.1:8082;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
        proxy_buffering off;
    }

    location /health {
        return 200 "ok\n";
        add_header Content-Type text/plain;
    }
}
```

Команды установки:

```bash
sudo cp /opt/bitrix-bot/server-side/nginx /etc/nginx/sites-available/bitrix-bot
sudo nano /etc/nginx/sites-available/bitrix-bot
sudo ln -sf /etc/nginx/sites-available/bitrix-bot /etc/nginx/sites-enabled/bitrix-bot
sudo nginx -t
sudo systemctl reload nginx
```

### Если нужен HTTPS (ручная установка)

При автоматической установке через `install.sh` сертификат выпускается скриптом через **acme.sh**. При ручной установке:

#### Установка acme.sh

```bash
curl https://get.acme.sh | sh -s email=your@email.com
source ~/.bashrc
```

#### Выпуск сертификата

```bash
# Остановите nginx на время выпуска (standalone-режим)
sudo systemctl stop nginx

~/.acme.sh/acme.sh --issue -d bot.example.com --standalone

# Установка сертификата
mkdir -p /etc/ssl/bitrix-bot
~/.acme.sh/acme.sh --install-cert -d bot.example.com \
    --key-file       /etc/ssl/bitrix-bot/key.pem \
    --fullchain-file /etc/ssl/bitrix-bot/cert.pem \
    --reloadcmd      "systemctl reload nginx"

sudo systemctl start nginx
```

#### Пример HTTPS-конфига nginx с security headers

```nginx
# Rate limiting zones
limit_req_zone $binary_remote_addr zone=webhook:10m rate=30r/s;
limit_req_zone $binary_remote_addr zone=monitor:10m rate=10r/s;

# HTTP → HTTPS redirect
server {
    listen 80;
    server_name bot.example.com;

    location ^~ /bitrix/oauth/callback {
        access_log off;
        error_log /dev/null emerg;
        return 404;
    }

    location / {
        return 301 https://$host$request_uri;
    }
}

server {
    listen 443 ssl http2;
    server_name bot.example.com;

    ssl_certificate     /etc/ssl/bitrix-bot/cert.pem;
    ssl_certificate_key /etc/ssl/bitrix-bot/key.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305;
    ssl_prefer_server_ciphers on;
    ssl_session_timeout 1d;
    ssl_session_cache   shared:SSL:10m;
    ssl_session_tickets off;

    # Security headers
    set $referrer_policy "strict-origin-when-cross-origin";
    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains; preload" always;
    add_header X-Content-Type-Options    nosniff always;
    add_header X-Frame-Options           DENY always;
    add_header X-XSS-Protection          "1; mode=block" always;
    add_header Referrer-Policy           $referrer_policy always;
    add_header Permissions-Policy        "camera=(), microphone=(), geolocation=()" always;

    client_max_body_size 100m;

    location = /bitrix/oauth/callback {
        access_log off;
        error_log /dev/null emerg;
        set $referrer_policy "no-referrer";
        proxy_hide_header Referrer-Policy;
        proxy_pass http://127.0.0.1:8090/bitrix/oauth/callback;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location ^~ /bitrix/oauth/callback {
        access_log off;
        error_log /dev/null emerg;
        return 404;
    }

    location /bitrix/bot {
        limit_req zone=webhook burst=50 nodelay;
        proxy_pass http://127.0.0.1:8081/bitrix/bot;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /telegram/webhook {
        limit_req zone=webhook burst=50 nodelay;
        proxy_pass http://127.0.0.1:8090/telegram/webhook;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /monitor {
        # Ограничение по IP (замените на свои)
        allow 1.2.3.4;
        deny all;

        limit_req zone=monitor burst=20 nodelay;
        proxy_pass http://127.0.0.1:8082;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
        proxy_buffering off;
    }

    location /health {
        return 200 "ok\n";
        add_header Content-Type text/plain;
    }

    location / {
        return 444;
    }
}
```

После этого внешний webhook URL в Bitrix должен иметь вид:

```text
https://bot.example.com/bitrix/bot
```

А monitoring dashboard будет доступен по адресу:

```text
https://bot.example.com/monitor
```

Если Telegram переведён на webhook, внешний URL для Bot API будет таким:

```text
https://bot.example.com/telegram/webhook
```

## 7. Настройка systemd для webhook-процесса

В репозитории есть шаблон `server-side/bitrix-bot.service`.

Установка:

```bash
sudo cp /opt/bitrix-bot/server-side/bitrix-bot.service /etc/systemd/system/bitrix-bot.service
sudo nano /etc/systemd/system/bitrix-bot.service
```

Проверьте, что внутри актуальны:

- `WorkingDirectory=/opt/bitrix-bot/server-side`;
- `EnvironmentFile=/opt/bitrix-bot/.env`;
- `ExecStart=/opt/bitrix-bot/.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8081`.

Применение:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now bitrix-bot.service
sudo systemctl status bitrix-bot.service
```

## 8. Настройка systemd для Telegram mirror-процесса

В репозитории уже есть шаблон `server-side/bitrix-telegram-mirror.service`.

Установка:

```bash
sudo cp /opt/bitrix-bot/server-side/bitrix-telegram-mirror.service /etc/systemd/system/bitrix-telegram-mirror.service
sudo nano /etc/systemd/system/bitrix-telegram-mirror.service
```

Проверьте, что внутри актуальны:

- `WorkingDirectory=/opt/bitrix-bot`;
- `EnvironmentFile=/opt/bitrix-bot/.env`;
- `ExecStart=/opt/bitrix-bot/.venv/bin/python /opt/bitrix-bot/main.py`.

Применение:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now bitrix-telegram-mirror.service
sudo systemctl status bitrix-telegram-mirror.service
```

## 9. Настройка systemd для monitoring dashboard

В репозитории уже есть шаблон `server-side/bitrix-monitor.service`.

Установка:

```bash
sudo cp /opt/bitrix-bot/server-side/bitrix-monitor.service /etc/systemd/system/bitrix-monitor.service
sudo nano /etc/systemd/system/bitrix-monitor.service
```

Проверьте, что внутри актуальны:

- `WorkingDirectory=/opt/bitrix-bot/server-side`;
- `EnvironmentFile=/opt/bitrix-bot/.env`;
- `ExecStart=/opt/bitrix-bot/.venv/bin/uvicorn monitor_app:app --host 127.0.0.1 --port 8082`.

Применение:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now bitrix-monitor.service
sudo systemctl status bitrix-monitor.service
```

## 10. Настройка webhook в Bitrix24

В Bitrix укажите адрес обработчика:

```text
https://bot.example.com/bitrix/bot
```

После этого зарегистрируйте нужные события Bitrix на этот URL в настройках вашего приложения или бота.

Если включён `TELEGRAM_WEBHOOK_ENABLED=true`, `main.py` сам вызывает `setWebhook`, затем проверяет результат через `getWebhookInfo`. При `TELEGRAM_WEBHOOK_STRICT_VERIFY=true` процесс не продолжит работу, если Telegram вернёт URL, отличный от ожидаемого.

## 11. Полезные команды для сопровождения

### Проверка статусов всех сервисов

```bash
sudo systemctl status bitrix-bot.service bitrix-telegram-mirror.service bitrix-monitor.service
```

### Проверка Telegram webhook через monitoring API

После запуска откройте `/monitor` или запросите status API и убедитесь, что `telegram_webhook.verified=true`, а `actual_url` совпадает с `expected_url`.

### Проверка внутреннего Bitrix bridge через monitoring API

В том же `/monitor` проверьте карточку Bitrix bridge:

- `reachable=true` означает, что monitoring dashboard достучался до `http://127.0.0.1:8090/health`;
- `mirror_bridge_enabled=true` означает, что основной процесс mirror-service действительно поднят в bridge-режиме;
- `verified=true` означает, что bridge включён и основной процесс отвечает корректным health payload.

### Просмотр логов webhook-процесса

```bash
journalctl -u bitrix-bot.service -f
```

### Просмотр логов Telegram-процесса

```bash
journalctl -u bitrix-telegram-mirror.service -f
```

### Просмотр логов monitoring dashboard

```bash
journalctl -u bitrix-monitor.service -f
```

### Перезапуск всех процессов после обновления кода

```bash
cd /opt/bitrix-bot
git pull
source .venv/bin/activate
pip install -r requirements.txt
sudo systemctl restart bitrix-bot.service
sudo systemctl restart bitrix-telegram-mirror.service
sudo systemctl restart bitrix-monitor.service
```

### Если вы добавили или удалили chat mapping через `/monitor`

После изменений в `chat_mappings` рекомендуется перезапустить mirror-сервис, чтобы он перечитал конфигурацию и состояние:

```bash
sudo systemctl restart bitrix-telegram-mirror.service
```

## 12. Краткий checklist после деплоя

1. `bitrix-bot.service` активен и отвечает на `http://127.0.0.1:8081/health`;
2. `bitrix-telegram-mirror.service` активен и не падает в цикле перезапуска;
3. `bitrix-monitor.service` активен и отвечает на `http://127.0.0.1:8082/monitor/health`;
4. NGINX проксирует `/bitrix/bot`, `/monitor` и при необходимости `/telegram/webhook`;
5. в `.env` задан `MONITOR_PASSWORD`;
6. `MIRROR_STATE_DB_PATH` указывает на один и тот же SQLite-файл для mirror и monitor;
7. в Bitrix зарегистрирован webhook URL `https://bot.example.com/bitrix/bot`;
9. HTTPS активен с TLS 1.2+ и security headers;
10. Fail2ban работает: `sudo fail2ban-client status`;
11. UFW включен: `sudo ufw status`;
12. Сервисы работают под пользователем `bitrix-bot`, а не `root`;
13. `/monitor` доступен только с разрешённых IP.
14. при включённом bridge `http://127.0.0.1:8090/health` отвечает успешно;
15. при включённом Telegram webhook внешний URL `https://bot.example.com/telegram/webhook` опубликован через nginx.

## Личное зеркалирование (пилот)

Пилот запускается в `bitrix-telegram-mirror.service`. Используйте одну копию сервиса для пилота. Личный вход работает с OAuth локального приложения, а события сотрудников поступают через `im.v2.Event.subscribe` и `im.v2.Event.get`. Для отдельного экземпляра пилота задайте `PERSONAL_ONLY=true`. Он использует только настройки Telegram и личного OAuth. В совмещённом режиме для общих групповых связок используются реквизиты основного чат-бота. [Подписка на пользовательские события](https://apidocs.bitrix24.ru/api-reference/chat-bots/chat-bots-v2/im.v2/events/event-subscribe.html)

### Настройте приложение и Telegram-бота

1. Выпустите действующий TLS-сертификат для публичного домена сервиса. Примените HTTPS-конфиг NGINX из установщика или из [шаблона](server-side/nginx).
2. В Битрикс24 откройте **Ресурсы разработчика** и создайте серверное локальное приложение. В поле **Путь вашего обработчика** задайте `https://bot.example.com/bitrix/oauth/callback`. Оставьте поле **Путь для первоначальной установки** пустым и выключите **Приложение само завершает установку**. Callback принимает `GET` полного OAuth. [Установка локального приложения](https://apidocs.bitrix24.ru/settings/app-installation/local-apps/installation-master.html) · [Полный OAuth](https://apidocs.bitrix24.ru/settings/oauth/)
3. Выдайте приложению право **Чат и уведомления** (`im`). Метод `profile` использует базовый scope. Установите приложение и дайте доступ двум сотрудникам пилота. Скопируйте `client_id` и `client_secret` из настроек установленного приложения. [Скоупы Битрикс24](https://apidocs.bitrix24.ru/api-reference/scopes/permissions.html) · [Метод profile](https://apidocs.bitrix24.ru/api-reference/common/users/profile.html)
4. В мини-приложении **@BotFather** откройте настройки этого бота и включите **Threaded Mode** для личных чатов. Проверьте, что Bot API `getMe` возвращает `has_topics_enabled=true`. Для проверки восстановления темы разрешите сотрудникам удалять темы в личке. PTB 22.7 поддерживает создание личных тем через `createForumTopic` из Bot API 9.4. [Темы в личных чатах](https://core.telegram.org/bots/features#topics-in-private-chats) · [Журнал изменений PTB](https://docs.python-telegram-bot.org/en/v22.7/changelog.html#22-7)

### Включите пилот в сервисе

Установите зависимости из обновлённого `requirements.txt`. Сгенерируйте ключ Fernet в закрытом терминале и создайте каталог для базы. В ручной установке используйте пользователя и группу из unit-файла mirror-сервиса.

```bash
/opt/bitrix-bot/.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
sudo install -d -m 0700 -o bitrix-bot -g bitrix-bot /var/lib/bitrix-bot/personal
```

Заполните `/opt/bitrix-bot/.env`. Адрес возврата должен совпадать с адресом в настройках приложения до символа. Храните `.env` с правами `0600` и сохраните ключ вместе с защищённой резервной копией конфигурации. Замена ключа делает ранее сохранённые токены нечитаемыми.

```dotenv
PERSONAL_BITRIX_PORTAL_URL=https://company.bitrix24.ru
PERSONAL_BITRIX_CLIENT_ID=local.REPLACE_ME
PERSONAL_BITRIX_CLIENT_SECRET=REPLACE_ME
PERSONAL_BITRIX_REDIRECT_URI=https://bot.example.com/bitrix/oauth/callback
PERSONAL_TOKEN_KEY=REPLACE_WITH_FERNET_KEY
PERSONAL_STATE_DB_PATH=/var/lib/bitrix-bot/personal/mirror.sqlite3
MIRROR_HTTP_HOST=127.0.0.1
MIRROR_HTTP_PORT=8090
UVICORN_LOG_LEVEL=info
```

Укажите `PERSONAL_BITRIX_OAUTH_SERVER=https://oauth.bitrix24.tech`, если портал использует этот сервер авторизации. Пустое значение выбирает `https://oauth.bitrix.info`. База по умолчанию называется `personal_mirror.sqlite3` в рабочем каталоге сервиса. При смене портала задайте новый путь к базе. При `TELEGRAM_WEBHOOK_ENABLED=false` обновления Telegram по-прежнему поступают через polling. Настройки OAuth включают внутренний HTTP-сервер автоматически.

```bash
sudo nginx -t
sudo systemctl reload nginx
sudo systemctl restart bitrix-telegram-mirror.service
sudo systemctl is-active bitrix-telegram-mirror.service
```

Чтобы остановить пилот целиком, очистите пять обязательных переменных `PERSONAL_*` и `PERSONAL_BITRIX_OAUTH_SERVER`, затем перезапустите сервис. Для удаления токенов сотрудника используйте **Отключить Битрикс** в его личном чате до остановки.

### Проверьте HTTPS и журналы

Внешний NGINX проксирует точный путь по HTTPS. По HTTP и для вариантов пути с завершающим слешем он возвращает `404` без переадресации. На этих маршрутах выключен access log, а error log направлен в `/dev/null`, поскольку сообщение об ошибке upstream может содержать query string. При включённом пилоте `main.py` выключает access log встроенного Uvicorn и заменяет уровень `trace` на `debug`. Для своего прокси или балансировщика примените те же правила для callback.

Выполните запросы с вымышленными параметрами. HTTPS-запрос без действующей попытки входа должен вернуть `400` с `Cache-Control: no-store` и `Referrer-Policy: no-referrer`. Ошибка TLS, `404` на точном HTTPS-пути или `502` требуют исправления до входа сотрудников.

```bash
since="$(date --iso-8601=seconds)"
marker="pilot-log-probe-$(date +%s)"
curl -sS -i "https://bot.example.com/bitrix/oauth/callback?code=${marker}-code&state=${marker}-state"
curl -sS -i "https://bot.example.com/bitrix/oauth/callback/?code=${marker}-code&state=${marker}-state"
curl -sS -i "http://bot.example.com/bitrix/oauth/callback?code=${marker}-code&state=${marker}-state"
sudo journalctl -u bitrix-telegram-mirror.service -u nginx --since "$since" --no-pager | grep -F "$marker"
sudo grep -F "$marker" /var/log/nginx/access.log /var/log/nginx/error.log
```

Ожидайте `400`, `404` и `404` соответственно. Обе проверки журналов должны дать пустой результат и код `1`. Если NGINX пишет в другие файлы, проверьте пути из действующего конфига. На отдельном пилотном стенде остановите mirror-сервис и повторите первый запрос с новым маркером. Ожидайте `502` и отсутствие маркера в журналах. После запроса запустите mirror-сервис.

### Проведите приёмку на двух аккаунтах

Используйте двух сотрудников одного портала, два личных чата с ботом и один общий групповой чат Битрикс24. Для входа отправьте `/start` или `/personal` в личке. Нажмите **Войти через Битрикс**, войдите под рабочим аккаунтом и нажмите **Подтвердить подключение** после проверки имени.

| Действие | Что проверить |
|---|---|
| Подключить первого сотрудника. Из второго Telegram попробовать подключить тот же аккаунт Битрикса, затем войти под аккаунтом второго сотрудника | Первая связь сохраняется при конфликте. После входа под вторым рабочим аккаунтом активны две отдельные связи. Проверьте доставку после истечения исходного access token. |
| Отправить личное сообщение с файлом от первого сотрудника второму | У получателя появляется тема с именем отправителя, текстом и файлом. Следующее сообщение приходит туда же. |
| Ответить текстом через действие **Ответить** | В исходном диалоге Битрикс24 появляется ответ от имени сотрудника с нативной цитатой. В Telegram видна одна копия. Обычное сообщение в той же теме отправляется в диалог без цитаты. |
| Ответить с файлом и подписью | Файл и подпись появляются одним сообщением от имени сотрудника в исходном диалоге без цитаты. В Telegram виден только отправленный сотрудником ответ. При отказе бот указывает имя файла. |
| Включить одну группу у обоих сотрудников. По очереди написать в неё из Битрикса, чтобы создать обе темы, затем отправить ещё одно сообщение | Третье сообщение получают оба. Выключите группу у одного сотрудника и проверьте, что следующее сообщение получает только второй. Список групп берётся из недавних диалогов. Проверьте, что в списке есть нужные группы портала. |
| Отправить собственное сообщение напрямую из Битрикса в диалог с активной темой | Копия приходит без звука. Собственное сообщение в новом диалоге не создаёт тему. |
| Исправить исходный текст или подпись в Битриксе и собственный текстовый ответ в Telegram | Правки появляются в другой системе. Ответ сохраняет связь с оригиналом и автором. |
| Перезапустить mirror-сервис при наличии событий в очереди | После запуска доставка продолжается. Уже доставленное сообщение повторно не публикуется. |
| Отключить первую связь, отправить сообщение в Битриксе и подключить ту же пару снова | Доставка останавливается в обе стороны. После входа новые сообщения приходят в прежнюю тему. Если удалить тему, следующее входящее создаёт её заново. |

Если Битрикс24 возвращает время события с точностью до секунды, сервис пропускает события из неполной секунды подключения или включения группы. Если Telegram потерял ответ на создание темы, следующее входящее сообщение может создать новую тему. В этом случае в личке может остаться пустая тема от первой попытки.

Текстовый ответ использует `im.message.add` с `REPLY_ID`. Для ответа с файлом `im.v2.File.upload` отправляет фото, документ, видео или аудио вместе с подписью от имени сотрудника. Обычный текст и файлы можно отправлять прямо в связанную тему Telegram. [Сообщения](https://apidocs.bitrix24.ru/api-reference/chats/messages/) · [Загрузка файла](https://apidocs.bitrix24.ru/api-reference/chat-bots/chat-bots-v2/im.v2/files/file-upload.html)

## 13. Безопасность

### Переменные безопасности в `.env`

| Переменная | Описание | По умолчанию |
|---|---|---|
| `MIRROR_INTERNAL_WEBHOOK_SECRET` | Секрет внутреннего bridge между `server-side/app.py` и `main.py` | (обязательный для bridge) |
| `TELEGRAM_WEBHOOK_SECRET` | Secret token для Telegram webhook | (обязательный для webhook mode) |
| `MAX_FILE_SIZE_BYTES` | Макс. размер файла для пересылки | `104857600` (100 МБ) |
| `FILE_CACHE_DIR` | Каталог кэша файлов | `/opt/bitrix-bot/file_cache` |
| `FILE_CACHE_MAX_BYTES` | Макс. общий размер кэша | `10737418240` (10 ГБ) |
| `DB_CLEANUP_MAX_AGE_SECONDS` | Время жизни записей в БД | `604800` (7 дней) |
| `BITRIX_LOG_PATH` | Путь к лог-файлу webhook | `server-side/bitrix.log` |

### Проверка состояния безопасности

```bash
# Статус Fail2ban
sudo fail2ban-client status
sudo fail2ban-client status nginx-limit-req

# Статус файрвола
sudo ufw status verbose

# Проверка сервисного пользователя
ps aux | grep bitrix-bot

# Проверка SSL
curl -I https://bot.example.com/health

# Проверка webhook-аутентификации (должен вернуть 403)
curl -X POST https://bot.example.com/bitrix/bot -d '{}'
```

## 13. Что должно быть в одном репозитории

Чтобы репозиторий был самодостаточным, в нём уже должны лежать:

- исходники Python;
- `requirements.txt`;
- `.env` шаблон (`env.example` или `server-side/bitrix-bot.env.example`);
- `server-side/nginx`;
- `server-side/bitrix-bot.service`;
- `server-side/bitrix-telegram-mirror.service`;
- `server-side/bitrix-monitor.service`;
- эта инструкция `DEPLOYMENT.md`.

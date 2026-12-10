# BitrixMirroring

Бот и набор сервисов для двустороннего зеркалирования сообщений между **Telegram-группами** (включая темы форумов) и **чатами коробочного Битрикс24**.

Проект позволяет сотрудникам общаться в привычном Telegram-чате, синхронизируя сообщения, редактирования, удаления, реакции и вложения с соответствующим диалогом в Битрикс24. Bitrix-сторона работает напрямую через **REST API коробочного Битрикс24** (входящий вебхук администратора + `imbot.v2.Event.get` в режиме `fetch`).

## Что умеет проект

- зеркалировать сообщения **Telegram → Битрикс24** и **Битрикс24 → Telegram**;
- поддерживать **несколько связок чатов** (включая отдельные темы Telegram-форумов) с управлением через **веб-панель мониторинга** и команды `/connect` / `/disconnect`;
- синхронизировать **редактирование сообщений** в обе стороны и **удаление сообщений** из Битрикс24 в Telegram;
- синхронизировать **реакции Telegram ↔ лайки Битрикс24**;
- передавать **вложения, изображения, пересланные сообщения, ответы/цитаты, опросы, контакты и геолокацию**;
- хранить служебное состояние в **SQLite** без сохранения полного текста переписки;
- автоматически подавлять циклы и повторную доставку уже отражённых сообщений;
- управлять маппингами (включая экспорт/импорт), режимом зеркалирования, бэкапом/восстановлением и диагностикой Telegram webhook через **веб-панель мониторинга** (`/monitor`);
- управлять установкой, обновлением, удалением и регистрацией бота через интерактивное терминальное меню (`tui.py`) и `install.sh`.

## Состав репозитория

- `main.py` — точка входа основного Telegram-бота и встроенного HTTP-сервера (health-check и Telegram webhook).
- `mirror_service.py` — основная логика двусторонней синхронизации, очереди отправки, fetch loop Битрикс (`imbot.v2.Event.get`) и подавления дублей.
- `bitrix_client.py` — клиент для вызова REST API коробочного Битрикс24 (сообщения, редактирования, лайки, файлы, события бота).
- `handlers.py` — обработчики Telegram-команд (`/start`, `/whereami`, `/connect`, `/disconnect`, `/clear`), сообщений, редактирований и реакций.
- `mirror_state_store.py` — SQLite-хранилище курсоров, связей между сообщениями, состояния реакций и маппингов чатов.
- `models.py` — внутренние модели сообщений, вложений, событий и связок чатов.
- `settings.py` — загрузка и валидация конфигурации из переменных окружения.
- `tui.py` — терминальное меню управления установленным сервисом (`/opt/bitrix-bot`).
- `install.sh` — интерактивный и конфигурируемый (`-c/--config`, `--update`, `--uninstall`) установщик для Linux (`systemd`, `nginx`, Let's Encrypt).
- `server-side/register_bot.py` — скрипт однократной регистрации/проверки/удаления чат-бота `imbot.v2` через REST.
- `server-side/monitor_app.py` — административная web UI для мониторинга, управления связками чатов, бэкапа/восстановления БД и настроек.
- `DEPLOYMENT.md` — подробная инструкция по установке на сервер с `systemd` и `nginx`.

## Архитектура

В типовой схеме используются два независимых процесса:

1. **Mirror service** (`main.py` / `bitrix-telegram-mirror.service`) — основной процесс, который:
   - получает апдейты Telegram через polling или встроенный webhook;
   - отправляет новые сообщения, правки, реакции и файлы в Битрикс24;
   - запускает фоновый fetch loop, опрашивающий события Битрикс через REST коробки (`imbot.v2.Event.get`).
2. **Monitoring dashboard** (`server-side/monitor_app.py` / `bitrix-monitor.service`) — HTTP endpoint и web-интерфейс для просмотра состояния сервиса, логов, диагностики Telegram webhook, управления связками чатов и резервного копирования.

## Как это работает

### Telegram → Битрикс

Когда в связанной Telegram-группе (или теме форума) приходит сообщение, бот:

1. проверяет наличие активной связки чата в SQLite (`mirror_state_store.py`);
2. отбрасывает служебные сообщения и сообщения других ботов;
3. преобразует форматирование и rich-сообщения (пересылки, ответы, медиа, опросы, локации, контакты) и добавляет метаданные (название чата, отправитель);
4. отправляет сообщение или файл в соответствующий диалог Битрикс24 через REST;
5. сохраняет связь между Telegram `message_id` и Битрикс `message_id` в SQLite.

### Битрикс → Telegram

Запускается единый fetch-цикл событий Битрикс:

1. сервис читает последний обработанный `offset` событий для бота;
2. опрашивает новые события через `imbot.v2.Event.get`;
3. обрабатывает новые сообщения (`ONIMBOTV2MESSAGEADD`), редактирования (`ONIMBOTV2MESSAGEUPDATE`), удаления (`ONIMBOTV2MESSAGEDELETE`) и изменения реакций (`ONIMBOTV2REACTIONCHANGE`);
4. последовательно сохраняет прогресс (`offset`) после каждого успешного события.

### Редактирования, удаления и реакции

- Редактирование сообщения синхронизируется в обе стороны по сохранённой в SQLite связи `message_id`.
- Реакции в Telegram синхронизируются с лайками в Битрикс24 и обратно.
- Удаление сообщений поддерживается в направлении **Битрикс24 → Telegram** (Telegram Bot API не отправляет событие удаления в обычном режиме бота).

## Требования

- Python **3.11+**;
- доступ к **Telegram Bot API**;
- доступ к **коробочному Битрикс24** — входящий вебхук администратора (`https://портал/rest/<id>/<код>/`) со скоупами `imbot, im, disk`;
- для production-развёртывания: Linux-сервер, `systemd`, `nginx` и при необходимости TLS.

## Установка и быстрый старт

### Автоматическая установка на сервер (рекомендуется)

Терминальное меню управления (Python 3, без дополнительных зависимостей):

```bash
sudo python3 tui.py
# После установки:
sudo python3 /opt/bitrix-bot/tui.py
```

Меню позволяет выполнить установку, полное удаление, обновление, проверку статуса `systemd`-сервисов, просмотр ID бота Битрикс24, просмотр маппингов чатов и снятие регистрации бота.

Либо запустите установщик напрямую:

```bash
git clone https://github.com/nex77qoz/BitrixMirroring.git
cd BitrixMirroring
sudo bash install.sh
```

Скрипт интерактивно соберёт конфигурацию (или примет файл конфигурации через `-c/--config`), установит зависимости, зарегистрирует бота в Битрикс24, настроит `systemd`-сервисы, `nginx` и SSL-сертификат (Let's Encrypt).

Обновление и удаление:

```bash
sudo bash /opt/bitrix-bot/install.sh --update
sudo bash /opt/bitrix-bot/install.sh --uninstall
```

Подробная инструкция по серверному развёртыванию: [`DEPLOYMENT.md`](./DEPLOYMENT.md).

---

### Ручная установка (локальная разработка)

#### 1. Клонирование репозитория и виртуальное окружение

```bash
git clone https://github.com/nex77qoz/BitrixMirroring.git
cd BitrixMirroring
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

#### 2. Настройка переменных окружения

```bash
cp env.example .env
```

Минимально нужно заполнить:

- `TELEGRAM_BOT_TOKEN`
- `BITRIX_WEBHOOK_URL` — входящий вебхук администратора со скоупами `imbot, im, disk`
- `BITRIX_BOT_TOKEN` — секрет владения ботом (выдаётся при регистрации)
- `BITRIX_BOT_ID` — числовой ID бота

Бот регистрируется один раз через REST (`imbot.v2.Bot.register`, `type=supervisor`, `eventMode=fetch`) скриптом `server-side/register_bot.py`:

```bash
python3 server-side/register_bot.py "$BITRIX_WEBHOOK_URL" "" "Telegram Mirror V2"
```

Полученный `BITRIX_BOT_ID` и `BITRIX_BOT_TOKEN` нужно записать в `.env`, а бота добавить во все зеркалируемые чаты Битрикс24.

#### 3. Запуск основного mirror-сервиса и дашборда

```bash
python main.py
```

В отдельном терминале (при необходимости):

```bash
export MONITOR_PASSWORD='change-me'
uvicorn server-side.monitor_app:app --host 127.0.0.1 --port 8082
```

#### 4. Telegram-команды и привязка чатов

- `/start` — проверка, что бот запущен;
- `/whereami` — показывает `chat_id`, тип чата, название и `message_thread_id`;
- `/connect <BitrixChatId> [Token]` — связывает текущий Telegram-чат (или тему форума) с чатом Битрикс24 (токен можно сгенерировать командой `/tg_connect` в чате Битрикса);
- `/disconnect` — отвязывает текущий Telegram-чат от Битрикс24;
- `/clear` — удаляет служебные ответы бота в группе.

Также управлять связками чатов, экспортировать/импортировать их и делать бэкап можно через веб-панель мониторинга (`/monitor`).

## Основные переменные окружения

Полный шаблон с комментариями смотрите в [`env.example`](./env.example).

### Обязательные

- `TELEGRAM_BOT_TOKEN` — токен Telegram-бота.
- `BITRIX_WEBHOOK_URL` — URL входящего вебхука портала (`https://портал/rest/<id>/<код>/`, скоупы `imbot, im, disk`).
- `BITRIX_BOT_TOKEN` — секрет владения ботом (выдаёт `server-side/register_bot.py`).
- `BITRIX_BOT_ID` — числовой ID бота из `imbot.v2.Bot.register`.

### Поведение Битрикс и форматирование

- `BITRIX_VERIFY_SSL=true` (`false` — для самоподписанного сертификата портала)
- `BITRIX_MIN_REQUEST_INTERVAL_SECONDS=0`
- `BITRIX_BOT_NAME=Telegram Mirror V2`
- `PREFIX_WITH_CHAT_TITLE=true`
- `PREFIX_WITH_SENDER=true`
- `BITRIX_DISABLE_LINK_PREVIEW=true`

### Направления синхронизации

- `SYNC_TELEGRAM_TO_BITRIX=true`
- `SYNC_BITRIX_TO_TELEGRAM=true`

### Сеть, очереди и устойчивость к ошибкам

- `REQUEST_TIMEOUT_SECONDS=20`
- `ENABLE_SOCKS5_PROXY=false` / `SOCKS5_PROXY_URL=`
- `BITRIX_POLL_INTERVAL_SECONDS=2`
- `BITRIX_RETRY_ATTEMPTS=4`
- `BITRIX_RETRY_BASE_DELAY_SECONDS=1`
- `BITRIX_RETRY_MAX_DELAY_SECONDS=15`
- `BITRIX_POLL_ERROR_BACKOFF_SECONDS=2`
- `BITRIX_POLL_MAX_BACKOFF_SECONDS=30`
- `BITRIX_MAX_CONCURRENT_REQUESTS=5`
- `BITRIX_SEND_QUEUE_MAXSIZE=1000`
- `BITRIX_SEND_WORKERS=2`
- `BITRIX_RESCAN_RECENT_MESSAGES_LIMIT=100`

### Telegram webhook

- `MIRROR_HTTP_HOST=127.0.0.1`
- `MIRROR_HTTP_PORT=8090`
- `TELEGRAM_WEBHOOK_ENABLED=false` (`true` — включает webhook вместо polling)
- `TELEGRAM_WEBHOOK_PUBLIC_URL=https://bot.example.com`
- `TELEGRAM_WEBHOOK_PATH=/telegram/webhook`
- `TELEGRAM_WEBHOOK_SECRET=`
- `TELEGRAM_WEBHOOK_DROP_PENDING_UPDATES=false`
- `TELEGRAM_WEBHOOK_STRICT_VERIFY=true`

### Файлы, кэш и база данных

- `MAX_FILE_SIZE_BYTES=104857600` (100 МиБ)
- `BITRIX_MAX_UPLOAD_FILE_BYTES=31457280` (30 МиБ; учитывайте `post_max_size` PHP)
- `FILE_CACHE_DIR=` / `FILE_CACHE_MAX_BYTES=10737418240`
- `MIRROR_STATE_DB_PATH=mirror_state.sqlite3`
- `DB_CLEANUP_MAX_AGE_SECONDS=604800` (7 дней)

## Где хранятся данные

Проект хранит служебное состояние в SQLite-файле `MIRROR_STATE_DB_PATH`, включая:

- связи между сообщениями Telegram и Битрикс24;
- курсоры событий и ревизии сообщений Битрикс24;
- состояние реакций/лайков;
- маппинги чатов и одноразовые токены подключения.

## Ограничения и особенности

- Поддерживаются **группы**, **супергруппы** и **темы форумов** Telegram.
- Сообщения от Telegram-ботов игнорируются, чтобы избежать зацикливания.
- Часть служебных Telegram-событий не зеркалируется.
- Для Битрикс24 → Telegram используется fetch-опрос событий (`imbot.v2.Event.get`), поэтому при отсутствии новых событий доставка происходит с интервалом `BITRIX_POLL_INTERVAL_SECONDS`.

## Production deployment

Для серверной установки, `systemd` unit-файлов, настройки `nginx`, TLS и webhook URL используйте [`DEPLOYMENT.md`](./DEPLOYMENT.md).

В каталоге `server-side/` находятся шаблоны и утилиты для production:

- `bitrix-telegram-mirror.service`
- `bitrix-monitor.service`
- `bitrix-bot.env.example`
- `nginx`
- `register_bot.py`
- `monitor_app.py`

## Проверки и тесты

Установка dev-зависимостей:

```bash
pip install -r requirements-dev.txt
```

Запуск линтера, проверки типов и тестов (как в `.github/workflows/ci.yml`):

```bash
ruff check .
mypy --ignore-missing-imports --check-untyped-defs .
pytest tests/ -v
```

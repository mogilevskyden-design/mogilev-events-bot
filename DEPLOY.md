# Перенос бота с ПК в облако

Бот — обычный long-running Python-процесс. Ему нужен постоянно работающий сервер (не serverless с таймаутами), плюс чуть диска под Chromium (скрины зала).

## Вариант 1 (рекомендую): Oracle Cloud Always Free

У Oracle есть постоянно бесплатный ARM-сервер: **4 ядра / 24 ГБ ОЗУ без срока действия**. Этого хватает с запасом. Регистрация с картой, но списаний нет, если не переходить на платные тарифы.

### Шаги

1. Зарегистрируйтесь → Create a VM Instance → Image: **Ubuntu 24.04 ARM**, Shape: **VM.Standard.A1.Flex** (4 OCPU / 24 GB), сеть — default, публичный IP.
2. Откройте порт/подключитесь по SSH.
3. Подготовьте сервер:

```bash
sudo apt update && sudo apt -y install python3-venv python3-pip git
sudo mkdir -p /opt/mogilev-bot && sudo chown $USER /opt/mogilev-bot
cd /opt/mogilev-bot
python3 -m venv venv
venv/bin/pip install -U pip
```

4. Скопируйте сюда файлы проекта (кроме `.env`, `events.db`, `bot.log`).
5. Установите зависимости и браузер для скринов:

```bash
venv/bin/pip install -r requirements.txt
venv/bin/playwright install chromium --with-deps
```

6. Создайте `.env` (без кавычек вокруг токена):

```bash
nano /opt/mogilev-bot/.env
```

```
BOT_TOKEN=ваш_токен
TARGET_CHAT_ID=-1005807649478
POLL_MINUTES=10
DIGEST_HOUR=9
DIGEST_MINUTE=0
```

7. systemd-сервис:

```bash
sudo cp mogilev-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mogilev-bot
sudo systemctl status mogilev-bot
```

Логи: `journalctl -u mogilev-bot -f`.

## Koyeb, если веб-дашборд не загружается

Используйте CLI — он не зависит от дашборда:

```powershell
cd "C:\Users\Asus\Documents\Проект по умолчанию\mogilev-events-bot"
.\deploy_koyeb.ps1
```

Скрипт сам скачает CLI, откроет браузер для логина, создаст приложение `mogilev-bot`, прочитает переменные из `.env` и задеплоит сервис `mogilev-events-bot` как worker с Docker-сборкой.

## Вариант 2: Render (если Koyeb не работает)

В репозитории есть `render.yaml` — это Blueprint, который сам создаёт Web Service с Docker, health-check и всеми переменными. Достаточно:

1. `dashboard.render.com` → Sign in with GitHub.
2. New → **Blueprint** → выбрать репозиторий `mogilev-events-bot` → Apply.
3. Вписать `BOT_TOKEN` (единственная переменная без значения) → Deploy.

Если Blueprint недоступен, создайте сервис вручную:

1. `dashboard.render.com` → Sign in with GitHub.
2. New → **Web Service** → выбрать репозиторий `mogilev-events-bot`.
3. Environment: **Docker**, план **Free**.
4. Environment Variables:

```
BOT_TOKEN=...
TARGET_CHAT_ID=-1005807649478
POLL_MINUTES=10
DIGEST_HOUR=9
DIGEST_MINUTE=0
TOUR_POLL_MINUTES=10
TOUR_DEFAULT_MODE=all
TOUR_VERIFY_SALES=true
TOUR_VERIFY_OTHERS=false
SELF_PING_URL=https://mogilev-events-bot.onrender.com
```

`TOUR_VERIFY_SALES` открывает реальную страницу билетов (Playwright уже есть в Docker-образе) и не даёт боту соврать «билеты доступны», когда идёт только предпродажа. Казахстан проверяется всегда; `TOUR_VERIFY_OTHERS=true` добавит проверку нескольких ближайших дат в других странах.

5. Create Web Service.

`SELF_PING_URL` нужен, потому что бесплатный Render засыпает через 15 минут без входящих запросов — бот сам пингует свой адрес каждые 5 минут.

## Вариант 3: Koyeb / Render (Docker)

В репозитории есть `Dockerfile` и `Procfile`.

- Koyeb: New App → Deploy from GitHub → Environment: Docker → добавить переменные окружения из `.env` → Deploy.
- Render: New → Background Worker → Dockerfile → добавить Environment Variables → Deploy.

**Минусы бесплатных tier у Koyeb/Render:** могут засыпать при неактивности и просыпаться с задержкой; диск часто временный, поэтому `events.db` и `pending.json` сбрасываются при redeploy (бот снова пришлёт уже отправленные события). Для alerts «первым купить билет» надёжнее Oracle.

## Вариант 4: Google Cloud Run

Можно собрать контейнер и запустить как сервис с `--min-instances 1` (иначе будет cold start). Бесплатная квота есть, но при `min-instances=1` могут пойти списания сверх квоты.

## Переменные окружения

| Переменная | Назначение |
|---|---|
| `BOT_TOKEN` | токен от @BotFather |
| `TARGET_CHAT_ID` | ID группы (`-100…`) |
| `POLL_MINUTES` | интервал опроса афиши Могилёва |
| `TOUR_POLL_MINUTES` | отдельный опрос тура The Neighbourhood |
| `TOUR_DEFAULT_MODE` | стартовая подписка основного чата: `all` / `kz` / `off` |
| `TOUR_VERIFY_SALES` | проверять реальную страницу продажи, а не только API |
| `TOUR_VERIFY_OTHERS`, `TOUR_VERIFY_LIMIT` | проверять ещё N ближайших дат вне Казахстана |
| `DIGEST_HOUR`, `DIGEST_MINUTE` | время дайджеста (Минск) |
| `LOOKAHEAD_DAYS` | глубина афиши |
| `DRY_RUN`, `ONCE` | только для теста |

## Важно

- Токен и `.env` **не коммитить** в git (они в `.dockerignore`/`.gitignore`).
- Если бот уже запущен дома, перед переносом остановите его — иначе два экземпляра будут слать дубли (защита от второго экземпляра работает только на одном компьютере).
- Для полной переносимости базы можно примонтировать том и хранить `events.db` на нём.

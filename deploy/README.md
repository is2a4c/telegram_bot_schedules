# Развёртывание на Proxmox 9

Бот — один процесс с SQLite рядом. Полноценная ВМ под него избыточна:
достаточно LXC на 1 ядро и 512 МБ.

## Вариант 1 — LXC + systemd (рекомендую)

### 1. Создать контейнер

В веб-интерфейсе Proxmox: **Create CT**

- шаблон: `debian-13-standard` (Trixie — на нём же построен Proxmox 9);
- диск 4 ГБ, 1 ядро, 512 МБ RAM, swap 512 МБ;
- **unprivileged**, сеть DHCP;
- «Start after created».

Или из shell ноды:

```bash
pveam update && pveam download local debian-13-standard_13.0-1_amd64.tar.zst
pct create 201 local:vztmpl/debian-13-standard_13.0-1_amd64.tar.zst \
  --hostname media-bot --unprivileged 1 \
  --cores 1 --memory 512 --swap 512 \
  --rootfs local-lvm:4 --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --features nesting=1 --onboot 1 --start 1
```

Имя шаблона проверь через `pveam available --section system` — версия меняется.

### 2. Залить код

С Мака, из папки проекта:

```bash
tar czf /tmp/media_bot.tgz --exclude .venv --exclude '*.db*' --exclude bot.log .
```

Дальше на ноде Proxmox (замени 201 на свой CTID):

```bash
pct push 201 /tmp/media_bot.tgz /tmp/media_bot.tgz
pct exec 201 -- bash -c "mkdir -p /opt/media_bot && tar xzf /tmp/media_bot.tgz -C /opt/media_bot"
```

Файл `/tmp/media_bot.tgz` сначала скопируй на ноду (`scp`), затем `pct push`.

В архиве лежит `.env` с токеном бота — после распаковки удали архив
с ноды и из `/tmp` контейнера, чтобы токен не валялся в открытом виде.

### 3. Перенести базу

**Только через `.backup`** — база в режиме WAL, простой `cp` может дать битый файл:

```bash
sqlite3 media_bot.db ".backup '/tmp/media_bot_copy.db'"
```

Скопировать `/tmp/media_bot_copy.db` на ноду и положить внутрь контейнера
как `/opt/media_bot/media_bot.db`. Там же должен лежать `.env` с токеном
и списком админов.

### 4. Установить сервис

```bash
pct exec 201 -- bash /opt/media_bot/deploy/install.sh
```

Скрипт ставит python, venv, зависимости, заводит пользователя `mediabot`,
включает автозапуск и стартует бота.

### 5. Проверить

```bash
pct exec 201 -- journalctl -u media-bot -n 20 --no-pager
```

Должно быть «бот запущен» и «Start polling». Останови старый процесс на Маке,
иначе Telegram будет ругаться `Conflict: terminated by other getUpdates request` —
два бота на одном токене работать не могут.

## Вариант 2 — Docker

Если предпочитаешь контейнеры: в проекте есть `Dockerfile` и `docker-compose.yml`.
База монтируется в `./data`.

```bash
docker compose up -d --build
```

В LXC для Docker нужны `nesting=1` и `keyctl=1`:

```bash
pct set 201 --features nesting=1,keyctl=1
```

Либо, что надёжнее, поднять отдельную ВМ под Docker. В `docker-compose.yml` задан
`HEARTBEAT_FILE=/data/heartbeat`, чтобы heartbeat писался в примонтированный volume.

### Тайминги напоминаний и автопилота

Полный список переменных — в `.env.example`. Ключевые для фоновых задач:

- `REMIND_CHECK_MINUTES` (30) — период фоновой проверки напоминаний, эскалаций
  и автопилота;
- `REMIND_AFTER_HOURS` (24) и `REMIND_MAX` (1) — через сколько часов молчания
  напомнить назначенному и сколько раз;
- `ASSIGNMENT_SILENCE_HOURS` (3) — через сколько часов молчания напомнить ещё раз
  и отправить кураторам карточку с кандидатами на замену;
- `NOTIFICATION_TIMEZONE` (`Europe/Moscow`), `NOTIFICATION_START_HOUR` (9) и
  `NOTIFICATION_END_HOUR` (21) — дневное окно отправок и отсчёт времени до служения.

## Блокировка Telegram провайдером

В сети, где стоит контейнер, часть адресов Telegram недоступна: DNS отдаёт
`149.154.166.110`, а он не отвечает. Живые адреса в том же пуле есть — рабочий
прописан в `/etc/hosts` в обход DNS.

Чтобы это не превратилось в мину замедленного действия, поставлен таймер
`telegram-ip.timer`: каждые 10 минут `deploy/telegram_ip.py` проверяет, отвечает
ли Bot API через текущий адрес (три попытки — одиночный таймаут не в счёт).
Если адрес умер — перебирает пул, находит живой, прописывает и перезапускает бота.

Если в `.env` задан `PROXY_URL`, скрипт вместо перебора только проверяет живость
прокси и `/etc/hosts` не трогает: адрес Telegram резолвится на удалённой стороне
туннеля, а прямой запрос с российского IP светил бы настоящим `BOT_TOKEN`.

```bash
systemctl list-timers telegram-ip     # когда следующая проверка
python3 /opt/media_bot/deploy/telegram_ip.py   # прогнать вручную
journalctl -u telegram-ip -n 20       # что решал скрипт
```

Если однажды не найдётся ни одного живого адреса — скрипт напишет об этом в лог,
и тогда останется только VPN или прокси на стороне контейнера.

### Туннель вместо перебора IP

На практике провайдер иногда режет вообще все известные адреса разом (и заодно
github.com) на несколько минут — тогда `telegram-ip.timer` бессилен, ждать
приходится до следующей проверки. Рабочий обход — туннель наружу.

Сейчас это **xray** с протоколом VLESS + XHTTP + REALITY.

1. Бинарник лежит в `/usr/local/bin/xray`, базы GeoIP/GeoSite — в
   `/usr/local/share/xray/` (без `geoip.dat` xray не стартует вовсе: правило
   `geoip:private` в `routing` тянет базу при старте).
2. Клиентский конфиг — `/etc/xray/config.json`, права `640 root:mediabot`
   (внутри UUID и ключи REALITY, то есть фактически доступ к туннелю; юнит
   работает под `mediabot`). Локально поднимает SOCKS5 (`127.0.0.1:1080`) и
   HTTP-прокси (`127.0.0.1:1081`) — порты те же, что были у hysteria, так что
   `.env` менять не пришлось.
3. Юнит `xray-client.service` держит его постоянно поднятым. Перед стартом
   юнит проверяет конфиг (`xray run -test`) и поднимает его от пользователя
   `mediabot` с `ProtectSystem=strict`.
4. В `.env` бота — `PROXY_URL=http://127.0.0.1:1081`: `bot.py` передаёт его в
   `AiohttpSession(proxy=...)` (нужен пакет `aiohttp-socks`, уже в
   `requirements.txt`), и все запросы к Bot API идут через туннель, а не
   напрямую по обрезаемой провайдером сети. `media-bot.service` стартует
   после `xray-client.service`.

```bash
systemctl status xray-client       # жив ли туннель
journalctl -u xray-client -f       # логи подключения
curl -x http://127.0.0.1:1081 https://api.telegram.org   # проверить руками
curl -x http://127.0.0.1:1081 https://api.ipify.org       # откуда выходим
```

Установка с нуля (бинарь качается с GitHub — с самого хоста curl до github
работает не всегда, тогда залей `xray` вручную как раньше):

```bash
bash /opt/media_bot/deploy/xray/install_xray.sh
```

Смена туннеля: заполнить `deploy/xray/config.json.example` по новой ссылке —
`address` и `serverName` из хоста, `id` из UUID, `password` из `pbk=`
(в Xray 26.x это переименованный `publicKey`), `shortId` из `sid=`,
`xhttpSettings.path` из `path=`, `serverName` из `sni=` — и перезалить:

```bash
install -m 640 -o root -g mediabot deploy/xray/config.json /etc/xray/config.json
systemctl restart xray-client
```

Права важны: если конфиг окажется `600 root:root` (обычный дефолт после
`cp`/`scp`), юнит под `mediabot` не сможет его прочитать и уйдёт в цикл
рестартов — бот при этом молча останется без прокси.

`network: "xhttp"` с `path` **матчится точно**, лишний слеш в конце даёт 404
при вроде правильных настройках — переносить из ссылки символ в символ.
`flow` для XHTTP оставляется пустым (vision с XHTTP несовместим).
`fingerprint` обязан лежать **внутри** `realitySettings`: на верхнем уровне
`streamSettings` Xray его молча игнорирует и подставляет Chrome вместо Firefox —
а `xray run -test` такую ошибку не ловит.

Когда узел ляжет, процесс xray **не упадёт** — он останется `active` и просто
не сможет соединиться, поэтому `Restart=always` тут не сработает. Помогает
`watchdog.timer`: заметив, что heartbeat бота устарел, он сначала проверяет
прокси и, если виноват прокси, перезапускает `xray-client`, а не бота
(перезапуск бота при мёртвом туннеле бесполезен — получит тот же `ProxyError`).

Если `PROXY_URL` в `.env` пустой — бот работает как раньше, напрямую
(прокси полностью опционален).

## Бэкапы

Два уровня, оба нужны.

**Proxmox** — vzdump по расписанию: *Datacenter → Backup → Add*, ежедневно,
хранить 7 копий. Это снимок всего контейнера.

**База отдельно** — история служений живёт в `media_bot.db`. Крон уже настроен
на 03:30 ежедневно:

```bash
30 3 * * * /usr/bin/python3 /opt/media_bot/deploy/backup.py
```

Скрипт `deploy/backup.py` делает честный `.backup` (простой `cp` при WAL даёт
битый файл), жмёт gzip в `/var/backups/media_bot` и держит 30 дней.

## Обновление кода

После мержа в `main` GitHub Actions запускает деплой
(`.github/workflows/deploy.yml`, environment `production`):

1. заходит на сервер по SSH;
2. передаёт `deploy/update.sh` на stdin и выполняет его;
3. скрипт делает бэкап базы в `/var/backups/media_bot/deploy-backup.db`,
   выполняет `git fetch` + `git reset --hard FETCH_HEAD`, `pip install`,
   `chown`, `systemctl restart` и до десяти секунд ждёт живой статус;
4. при любом сбое скрипт останавливает сервис, восстанавливает базу из бэкапа,
   откатывает код на предыдущий коммит, ставит старые зависимости и поднимает
   сервис обратно — job при этом остаётся красным.

Однократная подготовка сервера — перевести каталог на git-клон:

```bash
cd /opt/media_bot
git init
git remote add origin https://github.com/is2a4c/telegram_bot_schedules.git
git fetch --depth=1 origin main
git reset --hard FETCH_HEAD
```

`.env` и `media_bot.db` не отслеживаются, поэтому reset их не удаляет.
Локальные правки `.py` на сервере при деплое перезаписываются — менять код
нужно только в репозитории.

Секреты репозитория (`Settings → Secrets and variables → Actions`):

| Секрет | Значение |
|---|---|
| `DEPLOY_HOST` | адрес сервера, доступный из GitHub Actions |
| `DEPLOY_USER` | `root` |
| `DEPLOY_PORT` | SSH-порт, например `22` |
| `DEPLOY_SSH_KEY` | приватный ключ, чья публичная часть лежит в `authorized_keys` |

Через `gh`:

```bash
gh secret set DEPLOY_HOST --body 192.168.0.14
gh secret set DEPLOY_USER --body root
gh secret set DEPLOY_PORT --body 22
gh secret set DEPLOY_SSH_KEY < ~/.ssh/media_bot_deploy
```

Важно: `DEPLOY_HOST` должен быть доступен из интернета. Приватный
`192.168.0.14` подойдёт только через проброс порта или туннель.

Ручной деплой разрешён только для `main` или полного 40-символьного SHA
коммита (например, для отката):

```bash
gh workflow run deploy -f ref=<main|полный-sha>
```

Если Actions недоступен, `deploy/update.sh` можно запустить на сервере
напрямую от root — он делает то же самое.

## Полезное

| Задача | Команда |
|---|---|
| логи вживую | `journalctl -u media-bot -f` |
| перезапуск | `systemctl restart media-bot` |
| статус | `systemctl status media-bot` |
| статус туннеля | `systemctl status xray-client` |
| консоль контейнера | `pct enter 201` |

Часовой пояс задан `Europe/Moscow` — бот считает даты служений по локальному
времени, при UTC расписание съедет на день.

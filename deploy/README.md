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
создаёт каталог бэкапов `/var/backups/media_bot` с правами `0700` (владелец
`mediabot:mediabot`) и устанавливает все `.service` и `.timer` из `deploy/`:
`media-bot`, `watchdog`, `telegram-ip` и `media-bot-backup`.

Без существующего `/opt/media_bot/.env` с непустым `BOT_TOKEN` скрипт выйдет
с ошибкой **до** `systemctl enable --now`: ни бот, ни таймеры не будут запущены
с битой конфигурацией. Заполните `.env` по образцу `.env.example` (комментарии
в `.env.example` стоят только на отдельных строках — systemd `EnvironmentFile`
не срезает комментарии в конце строки со значением) и повторно выполните
`bash /opt/media_bot/deploy/install.sh` или команду `systemctl enable --now`,
которую подскажет скрипт. Файл `.env` получает права `0600` и владельца `mediabot`.

### 5. Проверить

```bash
pct exec 201 -- journalctl -u media-bot -n 20 --no-pager
```

Должно быть «бот запущен» и «Start polling». Останови старый процесс на Маке,
иначе Telegram будет ругаться `Conflict: terminated by other getUpdates request` —
два бота на одном токене работать не могут.

## Вариант 2 — Docker

Если предпочитаешь контейнеры: в проекте есть `Dockerfile` и `docker-compose.yml`.
База и heartbeat монтируются в `./data` (`DB_PATH=/data/media_bot.db`,
`HEARTBEAT_FILE=/data/heartbeat`). Контейнер работает под непривилегированным
пользователем с фиксированным UID/GID `10001` (`USER 10001` в образе и
`user: "10001:10001"` в compose).

Перед первым запуском создай каталог и отдай его этому UID — иначе bind mount
останется root-овским и SQLite не сможет создать файл базы или WAL:

```bash
mkdir -p ./data
chown -R 10001:10001 ./data
docker compose up -d --build
```

Если `./data` раньше писал root, однократно выполни `chown -R 10001:10001 ./data`
при остановленном контейнере. Не запускай одновременно Docker-бота и
systemd-бота на одной базе (и одинаковом токене Telegram). Если потом переключаешься
обратно на systemd под `mediabot` — верни владельца файлов БД командой
`chown mediabot:mediabot media_bot.db*`.

`HEALTHCHECK` образа проверяет через `python -c` (без curl) свежесть heartbeat:
после стартового периода 90 с файл heartbeat старше 5 минут помечает контейнер
unhealthy.

В LXC для Docker нужны `nesting=1` и `keyctl=1`:

```bash
pct set 201 --features nesting=1,keyctl=1
```

Либо, что надёжнее, поднять отдельную ВМ под Docker.

### Тайминги напоминаний и автопилота

Полный список переменных — в `.env.example`. Ключевые для фоновых задач:

- `REMIND_CHECK_MINUTES` (30) — период фоновой проверки напоминаний, эскалаций
  и автопилота;
- `REMIND_AFTER_HOURS` (по умолчанию `24`, допускается любое значение от `0.5`)
  и `REMIND_MAX` (1, минимум `0` — без повторов) — через сколько часов молчания
  напомнить назначенному и сколько раз; скрытого порога 24 часа нет;
- `ASSIGNMENT_SILENCE_HOURS` (3, минимум `0.05`) — через сколько часов молчания
  напомнить ещё раз и отправить кураторам карточку с кандидатами на замену;
- `REMIND_CHECK_MINUTES` не может быть меньше `0.5` (защита от цикла `sleep(0)`);
- `NOTIFICATION_TIMEZONE` (`Europe/Moscow`), `NOTIFICATION_START_HOUR` (9, `0..23`)
  и `NOTIFICATION_END_HOUR` (21, `0..24`) — дневное окно отправок и отсчёт времени
  до служения.

Пустые значения (`REMIND_MAX=`) и нечисловой текст в числовых настройках не роняют
импорт `config.py`: берётся дефолт, затем значение ограничивается допустимыми
границами. Дни служений в коде не зашиты — они задаются расписаниями в SQLite.

Для MAX-бота webhook-режим включается только при одновременно заданных
`MAX_WEBHOOK_URL` и `MAX_WEBHOOK_SECRET`: без секрета URL игнорируется и остаётся
long polling, чтобы HTTP-приёмник не принимал неподписанные запросы.

## Блокировка Telegram провайдером

В сети, где стоит контейнер, часть адресов Telegram недоступна: DNS отдаёт
`149.154.166.110`, а он не отвечает. Живые адреса в том же пуле есть — рабочий
прописан в `/etc/hosts` в обход DNS.

Чтобы это не превратилось в мину замедленного действия, поставлен таймер
`telegram-ip.timer`: каждые 10 минут `deploy/telegram_ip.py` проверяет, отвечает
ли Bot API через текущий адрес (три попытки — одиночный таймаут не в счёт).
Если адрес умер — перебирает пул, находит живой, прописывает и перезапускает бота.

Если в `.env` задан `PROXY_URL` (схемы `http://`, `https://`, `socks5://`, `socks5h://`),
скрипт вместо перебора только проверяет живость прокси и `/etc/hosts` не трогает:
адрес Telegram резолвится на удалённой стороне туннеля, а прямой запрос с российского
IP светил бы настоящим `BOT_TOKEN`. Если прокси мёртв, скрипт пишет предупреждение
в лог и завершается с кодом `0` — oneshot-юнит не уходит в `failed`, а мёртвый IP
не записывается в `/etc/hosts`.

Сам `/etc/hosts` перезаписывается атомарно (временный файл рядом, сохранение прав
и `os.replace`; для mount point с `EBUSY`/`EXDEV` — запись в тот же inode). Скрипт
удаляет только свои записи для `api.telegram.org` и строки со своими маркерами,
комментарии с этим словом не затрагиваются. Токен в `getMe` передаётся в curl
через stdin-конфиг (`-K -`), поэтому его не видно в `ps` или `/proc/<pid>/cmdline`;
IP считается живым только при HTTP 200 и JSON `ok: true`. Парсер `.env` срезает
хвосты вида ` # комментарий` и окружающие кавычки.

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
`watchdog.timer` (каждые 5 минут): заметив, что heartbeat бота старше 10 минут,
он проверяет прокси через `curl -f` (HTTP 404/502 уже не считаются успехом).
Если виноват прокси, бот не перезапускается, а `xray-client` перезапускается
максимум 3 раза подряд; дальше паузы растут (30, 60, 60 минут) и в лог пишется
явное сообщение, что нужно проверить или заменить узел Xray. Счётчик хранится
в `/var/lib/media-bot/watchdog-state.json` с правами `0600` и переживает запуски
таймера и перезагрузку. Когда прокси восстанавливается, счётчик сбрасывается,
а бот при застрявшем heartbeat перезапускается.

Если `PROXY_URL` в `.env` пустой — бот работает напрямую (прокси опционален).
`install.sh` ставит и включает `watchdog.timer`. Проверка целостности скачиваемого
бинарника в `install_xray.sh` — сверка SHA-256 с файлом `.dgst` релиза (не GPG-подпись).

## Бэкапы

Два уровня, оба нужны.

**Proxmox** — vzdump по расписанию: *Datacenter → Backup → Add*, ежедневно,
хранить 7 копий. Это снимок всего контейнера.

**База отдельно** — история служений живёт в `media_bot.db`. Крон не нужен:
`install.sh` ставит и включает systemd-таймер `media-bot-backup.timer`
(`OnCalendar=*-*-* 04:00:00`, `Persistent=true` — пропущенный во время выключения
запуск выполнится после загрузки). Юнит `media-bot-backup.service` (`Type=oneshot`)
запускает `/usr/bin/python3 /opt/media_bot/deploy/backup.py` от пользователя `mediabot`
с жёсткими правами (`ProtectSystem=strict`, запись разрешена только в каталог бэкапов).

Канонический `deploy/backup.py` делает консистентную копию через SQLite backup API
(простой `cp` при WAL может дать битый файл), проверяет `PRAGMA integrity_check`,
упаковывает в `gzip` и атомарно заменяет конечный файл в `/var/backups/media_bot`.
Каталог имеет права `0700` (владелец `mediabot:mediabot`), архивы — `0600`, временные
файлы создаются уникальными через `tempfile.mkstemp` (параллельные запуски не
конфликтуют). Хранятся архивы 30 дней. `deploy/backup.sh` — тонкая обёртка над
`backup.py`, отдельной логики и ротации у неё нет.

Пути настраиваются переменными `DB_PATH` (по умолчанию `/opt/media_bot/media_bot.db`)
и `BACKUP_DIR` (по умолчанию `/var/backups/media_bot`), либо двумя позиционными
аргументами для ручного запуска. В `media-bot.service` путь БД намеренно оставлен
`/opt/media_bot/media_bot.db` (`ReadWritePaths=/opt/media_bot`), чтобы при обновлении
не переносить существующую продовую базу; heartbeat — `/opt/media_bot/heartbeat`.

```bash
systemctl start media-bot-backup.service          # ручной бэкап сейчас
systemctl list-timers media-bot-backup.timer      # следующий запуск
journalctl -u media-bot-backup.service -n 20      # результат последнего запуска
ls -la /var/backups/media_bot                    # архивы и права 0600
```

## Обновление кода

Деплой идёт только после зелёного job `verify` в `.github/workflows/deploy.yml`
(ruff, `unittest`, `bash -n` и `py_compile` скриптов `deploy/`). Сам workflow `CI`
также запускается и на `pull_request` (проверки `check (3.11)` и `check (3.13)`),
и на `push` в `main` — после мержа веток `main` не остаётся без прогона тестов.

Сам деплой (job `deploy` с `needs: verify`, environment `production`):

1. Заходит на сервер по SSH и передаёт `deploy/update.sh` на stdin.
2. Проверяет `DEPLOY_REF` (разрешены `A-Za-z0-9._/-`, без ведущего `-`, ведущего `/`
   и подстроки `..`), делает `git fetch` и проверяет, что `FETCH_HEAD` — коммит.
   **До этого момента сервис не останавливается и `trap` отката не установлен:**
   недоступный GitHub просто вернёт ошибку, а работающий бот продолжит работать.
3. Останавливает сервис (`systemctl stop media-bot`, `TimeoutStopSec=25` в unit,
   и бот корректно завершает фоновые задачи по SIGTERM), проверяет, что он остановлен.
4. На уже остановленном боте делает консистентный бэкап `media_bot.db` через SQLite
   backup API во временный файл с проверкой `PRAGMA integrity_check` и атомарно
   перекладывает его в `/var/backups/media_bot/deploy-backup.db`. Ответы людей,
   пришедшие до остановки, не теряются при последующем откате.
5. Делает `git reset --hard` на проверенный целевой коммит, `pip install` в `.venv`,
   `chown -R mediabot:mediabot` и запускает `systemctl start media-bot`.
6. До ~25 секунд проверяет здоровье: сервис `active`, появилась свежая отметка
   (mtime `heartbeat` новее момента старта или строка `бот запущен` в `journalctl`
   с момента старта) и процесс остаётся активным ещё 5 секунд подряд — поэтому
   бот, падающий через 2 секунды, проверку не проходит.
7. При сбое на шагах 3–6 срабатывает откат (с первой строки `trap - ERR`, без
   рекурсии): сервис останавливается, база восстанавливается атомарно (`cp` рядом
   и `mv` поверх; старые `-wal`/`-shm` удаляются только пока сервис остановлен),
   `git reset --hard` возвращает прежний коммит, ставятся его зависимости и сервис
   запускается обратно. Job при этом остаётся красным. На успехе перед выходом
   выполняется `trap - ERR`.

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

Дополнительно в `Settings → Secrets and variables → Actions` задайте variable или
secret `DEPLOY_KNOWN_HOSTS` с содержимым `known_hosts` сервера (строка вида
`[host]:port ssh-ed25519 AAAA...`, полученная по доверенному каналу, например с самого
сервера `cat /etc/ssh/ssh_host_ed25519_key.pub` с указанием хоста). Если
`DEPLOY_KNOWN_HOSTS` задан — workflow записывает его в `known_hosts` с правами `0600`
без `ssh-keyscan`, защищаясь от MITM. Если не задан — для совместимости используется
`ssh-keyscan` с предупреждением в логе job.

Через `gh`:

```bash
gh secret set DEPLOY_HOST --body 192.168.0.14
gh secret set DEPLOY_USER --body root
gh secret set DEPLOY_PORT --body 22
gh secret set DEPLOY_SSH_KEY < ~/.ssh/media_bot_deploy
gh variable set DEPLOY_KNOWN_HOSTS --body "$(ssh-keyscan -p 22 192.168.0.14 2>/dev/null)"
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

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

Либо, что надёжнее, поднять отдельную ВМ под Docker.

## Блокировка Telegram провайдером

В сети, где стоит контейнер, часть адресов Telegram недоступна: DNS отдаёт
`149.154.166.110`, а он не отвечает. Живые адреса в том же пуле есть — рабочий
прописан в `/etc/hosts` в обход DNS.

Чтобы это не превратилось в мину замедленного действия, поставлен таймер
`telegram-ip.timer`: каждые 10 минут `deploy/telegram_ip.py` проверяет, отвечает
ли Bot API через текущий адрес (три попытки — одиночный таймаут не в счёт).
Если адрес умер — перебирает пул, находит живой, прописывает и перезапускает бота.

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
приходится до следующей проверки. Рабочий обход — прокси/туннель наружу:

1. Бинарник `hysteria` (Hysteria2) лежит в `/usr/local/bin/hysteria`. Ставился
   вручную (скачан на другой машине с нормальным интернетом, залит по scp) —
   `curl` до `github.com` с этого хоста тоже не всегда работает.
2. Клиентский конфиг — `/etc/hysteria/client.yaml` (сервер/пароль/SNI из
   `hysteria2://` ссылки), локально поднимает SOCKS5 (`127.0.0.1:1080`) и
   HTTP-прокси (`127.0.0.1:1081`).
3. Юнит `hysteria-client.service` держит его постоянно поднятым.
4. В `.env` бота — `PROXY_URL=http://127.0.0.1:1081`: `bot.py` передаёт его в
   `AiohttpSession(proxy=...)` (нужен пакет `aiohttp-socks`, уже в
   `requirements.txt`), и все запросы к Bot API идут через туннель, а не
   напрямую по обрезаемой провайдером сети. `media-bot.service` стартует
   после `hysteria-client.service`.

```bash
systemctl status hysteria-client       # жив ли туннель
journalctl -u hysteria-client -f       # логи подключения
curl -x http://127.0.0.1:1081 https://api.telegram.org   # проверить руками
```

Если тоннель когда-нибудь понадобится сменить — новый `hysteria2://` парсится
руками (auth/host/port/sni) в `/etc/hysteria/client.yaml`, перезапуск —
`systemctl restart hysteria-client`. Если `PROXY_URL` в `.env` пустой — бот
работает как раньше, напрямую (прокси полностью опционален).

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

```bash
pct exec 201 -- systemctl stop media-bot
# залить новые файлы
pct exec 201 -- systemctl start media-bot
```

## Полезное

| Задача | Команда |
|---|---|
| логи вживую | `journalctl -u media-bot -f` |
| перезапуск | `systemctl restart media-bot` |
| статус | `systemctl status media-bot` |
| консоль контейнера | `pct enter 201` |

Часовой пояс задан `Europe/Moscow` — бот считает даты служений по локальному
времени, при UTC расписание съедет на день.

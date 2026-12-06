# Ferrum на my-vps: два независимых этапа за Caddy 2.11.4

Дата: `2026-12-05`. Публичные `80/443` на `my-vps` обслуживает контейнер
`timetrack-caddy` (Caddy `v2.11.4`). Размещение разделено на два этапа:

1. **лендинг** `ferrum.nuras.space` — только фрагмент Caddy и каталог статики;
2. **почтовая панель** `mail.ferrum.nuras.space` — добавляет сеть, Ferrum,
   PostgreSQL и Basic Auth.

Этап 1 не требует ни `FERRUM_BASIC_AUTH_HASH`, ни сети `ferrum_edge`, ни
контейнеров Ferrum/PostgreSQL. Этап 2 добавляет их поверх и не меняет
существующие сайты timetrack. На сервере в этом задании выполнены **только
команды чтения**: ничего не загружено, не удалено и не перезапущено.

## 1. Что выяснено на сервере (чтение)

| Что | Значение |
| --- | --- |
| Compose-файл, управляющий Caddy | `/opt/timetrack/docker-compose.prod.yml` |
| Compose-проект / рабочий каталог | `timetrack` / `/opt/timetrack` |
| Сервис и контейнер | `caddy` / `timetrack-caddy`, `restart: unless-stopped` |
| Образ | `caddy:2-alpine`, внутри `v2.11.4` |
| Порты | `80:80`, `443:443` (плюс `443/udp`; `2019/tcp` не публикуется) |
| Конфиг | bind `/opt/timetrack/Caddyfile` → `/etc/caddy/Caddyfile:ro` |
| Статика действующего сайта | bind `/opt/timetrack/dev-timetrack/public` → `/srv/dev-timetrack:ro` |
| Состояние Caddy | тома `timetrack_caddy_data` → `/data`, `timetrack_caddy_config` → `/config` |
| Сеть | `timetrack_timetrack` (в compose — `networks.timetrack`), IP `172.18.0.11` |
| Версия compose на сервере | `2.40.3` |

Caddyfile — **один файл**, а не каталог сниппетов, поэтому фрагменты
подключаются строками `import` из `/opt/timetrack/Caddyfile`. Рядом уже лежат
резервные копии `Caddyfile.backup-*` — та же практика используется ниже.

Другие сайты (`poscenter`, `cashback`, `carwash`, `agentdesk`, `t-скills`)
подключены к `timetrack_timetrack` как внешней сети своих compose-проектов.
Оверлеи Ferrum не трогают ни их, ни базовые сервисы: обновляется только
сервис `caddy` с `--no-deps`.

## 2. Локальные файлы

| Файл | Что это |
| --- | --- |
| `deploy/caddy/timetrack-caddy.landing.yml` | этап 1: только монтирования фрагмента и статики |
| `deploy/caddy/timetrack-caddy.panel.yml` | этап 2: сеть `ferrum_edge`, хеш, монтирование панели |
| `deploy/caddy/ferrum-landing.caddy` | фрагмент лендинга `ferrum.nuras.space` |
| `deploy/caddy/ferrum-mail.caddy` | фрагмент панели `mail.ferrum.nuras.space` |
| `deploy/caddy/ferrum.compose.yml` | Ferrum + PostgreSQL, без публикации портов |
| `deploy/caddy/app.env.example` | переменные только приложения (`DATABASE_URL`, `IMAP_*`) |
| `deploy/caddy/postgres.env.example` | переменные только PostgreSQL (`POSTGRES_*`) |
| `deploy/caddy/Dockerfile` | linux/amd64-образ `ferrum-app:local` |
| `.dockerignore` | в контекст сборки не попадает `target/` |
| `tests/compose/timetrack-caddy.prod.fixture.yml` | минимальная копия базового сервиса для `compose config` |
| `tests/check_deploy_compose.py` | проверка обоих этапов и разделения окружений |
| `tests/docker/ferrum.preview.yml` | стенд: синтетический Dovecot с TLS и CA |
| `tests/check_docker_deploy.py` | стенд: образ, Docker DNS, порты, SSE, отключение панели |
| `tests/compose/publish-caddy.fixture.yml` | копия общего Caddy с контрольным сайтом (свой проект/имена) |
| `tests/compose/publish-network.override.yml` | переименование внешней сети панели в сеть стенда |
| `tests/compose/publish-broken.override.yml` | монтирование некорректного фрагмента для сценария ошибки |
| `tests/check_publish_rollback.py` | полный цикл публикации/отката и проверка очистки |
| `tests/preview/runtime-deploy/`, `tests/preview/runtime-publish/` | генерируются прогонами (ключи, env, Caddyfile); в git не добавлять |

## 3. Что делают фрагменты

`ferrum-landing.caddy` — только статика и два правила:

* `handle /login` → `302` на `https://mail.ferrum.nuras.space/`;
* `/api`, `/api/v1/messages`, `/api/v1/events` → `404`, до Ferrum не доходит;
* всё остальное — `file_server` из `/srv/ferrum-landing`.

`ferrum-mail.caddy` — весь хост за `basic_auth` (страница, API и SSE),
`reverse_proxy ferrum-app:3000` с `flush_interval -1`. Хеш берётся из
`FERRUM_BASIC_AUTH_HASH`; имя `ferrum-app` — сервис в сети `ferrum_edge`.
Порт по умолчанию `3000`, переменная `FERRUM_UPSTREAM` нужна только стенду.

Фрагменты независимы: каждый — законченный блок сайта и подключается одной
строкой `import`.

## 4. Проверка обоих этапов через `docker compose config`

Команда: `python tests/check_deploy_compose.py` → **`38/38 checks passed`**,
код возврата `0`. Контейнеры не запускаются: проверяется только результат
слияния файлов на копии базового сервиса `timetrack-caddy`.

Ключевые результаты:

```text
[OK ] лендинг: состав сервисов | {caddy} (без Ferrum и PostgreSQL)
[OK ] лендинг: сети Caddy | {timetrack} (без ferrum_edge)
[OK ] лендинг: env без FERRUM_BASIC_AUTH_HASH
[OK ] лендинг: фрагмент Caddyfile | /etc/caddy/ferrum/ferrum-landing.caddy
[OK ] лендинг: тома /data и /config | timetrack_caddy_config, timetrack_caddy_data
[OK ] панель: сети Caddy | ferrum_edge + timetrack
[OK ] панель: basic auth хеш в env | FERRUM_BASIC_AUTH_HASH
[OK ] панель: тома /data и /config сохранены | timetrack_caddy_*
[OK ] панель: действующий Caddyfile сохранён | /etc/caddy/Caddyfile
[OK ] панель: статика timetrack сохранена | /srv/dev-timetrack
[OK ] панель: без FERRUM_BASIC_AUTH_HASH | exit != 0 с именем переменной
[OK ] окружения: ferrum-app получает IMAP и DATABASE_URL | DATABASE_URL + IMAP_*
[OK ] окружения: postgres получает только POSTGRES_* | POSTGRES_USER/PASSWORD/DB
[OK ] порты: ferrum-app не публикует хост | ports=[], expose=['3000']
[OK ] сети: postgres только internal | internal
```

Что именно доказано:

* этап 1 добавляет ровно два монтирования и **не** добавляет сеть, env,
  Ferrum или PostgreSQL;
* этап 2 добавляет `ferrum_edge`, `FERRUM_BASIC_AUTH_HASH`, фрагмент панели,
  при этом основная сеть `timetrack_timetrack`, порты `80/443`, действующий
  `Caddyfile`, статика `timetrack` и тома `/data`, `/config` остаются;
* без хеша этап 2 не собирается (`FERRUM_BASIC_AUTH_HASH не задан`);
* у приложения `DATABASE_URL` + `IMAP_*` и нет `POSTGRES_*`; у PostgreSQL
  только `POSTGRES_USER/PASSWORD/DB` и нет `IMAP_*`/`DATABASE_URL`;
* ни `ferrum-app`, ни `postgres` не имеют `ports` (только `expose: 3000`
  у приложения).

## 5. Проверка готового образа на локальном стенде

Сборка:

```text
docker build --platform linux/amd64 -f deploy/caddy/Dockerfile -t ferrum-app:local .
...
BUILD_EXIT=0
```

Команда стенда: `python tests/check_docker_deploy.py` → **`25/25 checks passed`**,
код возврата `0`. Стенд использует настоящий `deploy/caddy/ferrum.compose.yml`
и локальный override `tests/docker/ferrum.preview.yml` (Dovecot с TLS и
собственным CA). Caddy запущен в сети `ferrum_edge` **без** `--add-host` и
**без** `FERRUM_UPSTREAM`, то есть обращается к `ferrum-app:3000` через Docker DNS.

Фактический хвост прогона:

```text
[OK ] образ: платформа | linux/amd64
[OK ] БД: пустой том после initdb | 47080 KiB (46.0 MiB)
[OK ] Docker DNS: ferrum-app:3000 из ferrum_edge | HTTP 200
[OK ] ferrum-app: порты на хост | bindings={}, published=нет
[OK ] ferrum-postgres: порты на хост | bindings={}, published=нет
[OK ] сети: ferrum-app | ferrum_edge, ferrum_internal
[OK ] сети: postgres | ferrum_internal
[OK ] окружение контейнера ferrum-app | DATABASE_URL + IMAP_*, без POSTGRES_*
[OK ] окружение контейнера postgres | только POSTGRES_*, без IMAP_*/DATABASE_URL
[OK ] лендинг: / | 200, marker=True
[OK ] лендинг: /login | 302 → https://mail.ferrum.nuras.space/
[OK ] лендинг: /api/v1/messages | 404
[OK ] панель: /api/v1/events без пароля | 401, Basic realm="restricted"
[OK ] панель: /api/v1/messages с паролем | 200, JSON list len=0
[OK ] SSE: поток через Caddy | 200, text/event-stream
[OK ] SSE: синтетическое письмо | event=True, payload=True
[OK ] после отключения панели: лендинг | 200
[OK ] после отключения панели: mail.* | SSLError (TLS без сертификата)

image ferrum-app:local: 140724835 B (134.2 MiB)
empty postgres volume: 47080 KiB (46.0 MiB)

25/25 checks passed
```

Критерий независимости проверен буквально: после удаления
`import …ferrum-mail.caddy` и `caddy reload` лендинг продолжает отдавать
`200`, а `mail.*` перестаёт обслуживаться. Тест ничего не оставляет после
себя без `--keep`.

Отдельно сохранён прежний стенд `python tests/check_preview_caddy.py`
(**23/23**): он проверяет те же фрагменты на хостовом бинарнике Ferrum,
включая браузерную вкладку. Новый стенд дополняет его контейнерным запуском.

### 5.1. Публикация и откат на копии общего Caddy

Команда: `python tests/check_publish_rollback.py` → **`71/71 checks passed`**,
код возврата `0`. Это отдельный проект `ferrum_publish_test` с именами
`ferrum-publish-caddy`, `ferrum_publish_caddy_data`/`_config`,
`ferrum_publish_control`; порты `127.0.0.1:18080` и `127.0.0.1:18443`.
Контрольный сайт `control.publish.test` отдаёт уникальный маркер, поэтому
его `200` нельзя спутать с ответом Ferrum. Ресурсы `ferrum_deploy_test`
только читались: до и после прогона совпали ID контейнеров, сетей и томов.

| Шаг | Контрольный сайт | Лендинг | Импортов Ferrum | Примечание |
| --- | --- | --- | --- | --- |
| 0. Исходный сайт | 200 | TLS нет | 0 | контрольный сайт работает |
| 1. Добавить лендинг | 200 | 200 | 1 | recreate (новые монтирования) + import + reload |
| 2. Повторить добавление | 200 | 200 | 1 | без recreate, import не дублируется |
| 3. Ошибка: bad fragment | 200 | 200 | 1 | `validate` exit 1, reload не вызывался |
| 3b. Повтор после сбоя | 200 | 200 | 1 | тот же контейнер, import не дублируется |
| 4. Добавить панель | 200 | 200 | 2 | recreate (сеть/mount/env), mail без пароля = 401 |
| 5. Откат панели | 200 | 200 | 1 | reload, затем landing-only recreate |
| 6. Откат лендинга | 200 | TLS нет | 0 | reload, затем base recreate; тома на месте |

Что проверено дополнительно:

* после шага 5 лендинг отвечает `200` при снятой панели — критерий
  независимости выполнен на реальном Caddy;
* после полного отката совпали `Name`/`CreatedAt` томов
  `ferrum_publish_caddy_data`/`_config` и сохранился маркер в `/data`;
* каждый `import` после записи виден **внутри** контейнера
  (`docker exec … cat /etc/caddy/Caddyfile`), то есть отдельно смонтированный
  файл читается обновлённым без пересоздания;
* некорректный фрагмент (`this_directive_does_not_exist`) останавливается на
  `caddy validate`; контрольный сайт и лендинг всё это время отвечают `200`,
  потому что `reload` не выполнялся;
* хеш Basic Auth получен через stdin (`caddy hash-password` без `--plaintext`).

Очистка проверяется, а не предполагается: `docker compose down -v` → `exit 0`,
`docker network rm ferrum_publish_edge` → `exit 0`, затем скрипт убеждается,
что нет контейнеров, сетей и томов с меткой `ferrum_publish_test` и нет
объектов с именами `ferrum-publish-caddy`, `ferrum_publish_*`. Код возврата
теста ненулевой, если очистка неполная.

Локальная особенность Docker Desktop на Windows: после truncate одиночного
bind-файла контейнер может временно получить `cat: read error: No data
available`. Стенд поэтому удаляет строку фиксированной по длине перезаписью
того же inode; на Linux VPS достаточно `grep -v … > /tmp && cat /tmp > file`
(см. §7).

## 6. Диск: измерения и оценки

Замеры на `my-vps` (только чтение):

```text
$ df -h /
/dev/sda2  40G  35G  3.4G  92%  /

$ docker system df
TYPE            TOTAL  ACTIVE  SIZE      RECLAIMABLE
Images          58     19      12.44GB   4.553GB (36%)
Containers      31     28      85.53MB   72.75MB (85%)
Local Volumes   34     20      2.767GB   573.6MB (20%)
Build Cache     70     0       2.334GB   567.4MB
```

Фактические размеры Ferrum, полученные на стенде:

| Объект | Факт | Как измерено |
| --- | --- | --- |
| Образ `ferrum-app:local` (linux/amd64) | **140 724 835 B = 134.2 MiB** | `docker image inspect --format '{{.Size}}'` |
| Пустой том PostgreSQL после `initdb` | **47 080 KiB = 46.0 MiB** | `du -sk /var/lib/postgresql/data` до миграций |
| Заглушка лендинга | `736 B` | файл `tests/proxy/landing.html` |
| Статика панели Ferrum | `7.7 KB` | `static/index.html` |

Оценки (допущения, не измерения):

* настоящий лендинг с картинками и шрифтами — `5–20 MB`;
* сжатый дамп БД предпросмотра — `5–15 MB`;
* `docker save | gzip` для переноса образа — `45–60 MB` временно на сервере,
  после `docker load` архив удаляется.

Итог: фактическая постоянная часть — `134.2 MiB` образ + `46.0 MiB` пустая БД
≈ **`0.18 GB`**. С лендингом, письмами и одной копией дампа — **`0.3–0.4 GB`**;
резервировать `0.5 GB` по-прежнему безопасно. Свободных `3.4 GB` хватает.
Сборка образа **на сервере** не планируется: cargo добавил бы промежуточные
слои, поэтому образ переносится готовым.

Варианты освобождения места (только перечисление, ничего не выполнялось):
`docker image prune -a` (до `4.55 GB` неиспользуемых образов),
`docker builder prune` (`0.57 GB` кеша), `docker container prune` (`72 MB`),
`docker volume prune` (`0.57 GB`; сначала сверить список — там есть
`megapos_pilot_restore_20260811` на `406 MB`).

## 7. Подключение: два независимых этапа

Общее условие: DNS-записи для `ferrum.nuras.space` (этап 1) и
`mail.ferrum.nuras.space` (этап 2) должны указывать на этот сервер —
**по каждому семейству адресов отдельно**:

| Семейство | Запись | Значение |
| --- | --- | --- |
| IPv4 | `A` | `194.238.42.177` |
| IPv6 | `AAAA` | IPv6-адрес того же сервера; если IPv6 у сервера нет — записи `AAAA` быть не должно |

Нельзя оставлять `AAAA` на чужой/старый адрес: браузер пойдёт по IPv6 первым
и получит ошибку, хотя IPv4 работает. Проверять снаружи:

```bash
dig +short A ferrum.nuras.space
dig +short AAAA ferrum.nuras.space
dig +short A mail.ferrum.nuras.space
dig +short AAAA mail.ferrum.nuras.space
```

Если сервер слушает только IPv4, `AAAA` не создаётся вовсе. Настоящий
лендинг владелец передаёт отдельно; до этого используется заглушка.

### 7.0. Образ без сборки на сервере (нужен только этапу 2)

Собирается один раз на локальной машине под linux/amd64 и переносится:

```bash
docker build --platform linux/amd64 -f deploy/caddy/Dockerfile -t ferrum-app:local .
docker save ferrum-app:local | gzip -1 > ferrum-app-linux-amd64.tar.gz
scp ferrum-app-linux-amd64.tar.gz my-vps:/tmp/
ssh my-vps 'docker load -i /tmp/ferrum-app-linux-amd64.tar.gz && rm /tmp/ferrum-app-linux-amd64.tar.gz'
```

На сервере образ только загружается; `cargo`, Rust и build context не нужны.
Запуск ниже идёт с `--no-build`, поэтому случайная сборка на сервере невозможна.

### 7.0.1. Общие помощники: повторяемые import и проверка bind-файла

`/opt/timetrack/Caddyfile` смонтирован в контейнер **отдельным файлом**.
Поэтому его нельзя заменять (`sed -i`, `mv`, редактор с atomic save): новый
файл — новый inode, и работающий контейнер продолжит читать старый до
пересоздания. Дозапись и перезапись «на месте» сохраняют inode:

```bash
CADDYFILE=/opt/timetrack/Caddyfile
CADDY_CONTAINER=timetrack-caddy

add_import() {
  line="$1"
  grep -qxF "$line" "$CADDYFILE" || printf '%s\n' "$line" >> "$CADDYFILE"
  docker exec "$CADDY_CONTAINER" grep -qxF "$line" /etc/caddy/Caddyfile \
    || { echo "контейнер не видит $line" >&2; return 1; }
}

remove_import() {
  line="$1"
  grep -vxF "$line" "$CADDYFILE" > /tmp/Caddyfile.new
  cat /tmp/Caddyfile.new > "$CADDYFILE"   # тот же inode, не mv/sed -i
  ! docker exec "$CADDY_CONTAINER" grep -qxF "$line" /etc/caddy/Caddyfile
}

ferrum_imports() {
  docker exec "$CADDY_CONTAINER" \
    grep -c '^import /etc/caddy/ferrum/' /etc/caddy/Caddyfile || true
}
```

`grep -qxF` делает добавление идемпотентным: повторный запуск не создаёт
второй `import`. `remove_import` удаляет все вхождения строки. После каждой
операции помощник проверяет содержимое **внутри** контейнера, а не только на
хосте. `ferrum_imports` показывает `0/1/2` — столько строк Ferrum реально
видит Caddy.

Что требует пересоздания контейнера, а что — только reload:

| Действие | `up -d --no-deps caddy` (recreate) | `caddy reload` |
| --- | --- | --- |
| Первое подключение лендинга (новые mount) | да | после `add_import` |
| Повтор подключения лендинга | нет, контейнер тот же | да, идемпотентно |
| Подключение панели (сеть + mount + env) | да | после `add_import` |
| Удаление `import` панели | нет | да |
| Возврат к landing-only overlay | да | не нужен: стартует с одним import |
| Удаление `import` лендинга | нет | да |
| Возврат к базовому compose | да | не нужен |

### 7.1. Этап 1 — лендинг (без Ferrum, PostgreSQL и хеша)

```bash
# на сервере: файлы этапа 1
mkdir -p /opt/timetrack/ferrum/landing
#   ferrum-landing.caddy  -> /opt/timetrack/ferrum/ferrum-landing.caddy
#   landing/index.html    -> /opt/timetrack/ferrum/landing/index.html
#   timetrack-caddy.landing.yml -> /opt/timetrack/timetrack-caddy.landing.yml
cp /opt/timetrack/Caddyfile /opt/timetrack/Caddyfile.backup-$(date +%Y%m%d-%H%M%S)

# один раз пересоздать только Caddy: появляются два монтирования
cd /opt/timetrack
docker compose -p timetrack -f docker-compose.prod.yml \
    -f timetrack-caddy.landing.yml up -d --no-deps caddy

# подключить фрагмент идемпотентно и перечитать конфиг без перезапуска
add_import 'import /etc/caddy/ferrum/ferrum-landing.caddy'
ferrum_imports                      # 1
docker exec timetrack-caddy caddy validate \
    --config /etc/caddy/Caddyfile --adapter caddyfile
docker exec timetrack-caddy caddy reload \
    --config /etc/caddy/Caddyfile --adapter caddyfile

# проверки
curl -sS -o /dev/null -w '%{http_code}\n' https://ferrum.nuras.space/
curl -sSI https://ferrum.nuras.space/login | grep -i '^location:'
curl -sS -o /dev/null -w '%{http_code}\n' https://ferrum.nuras.space/api/v1/messages
```

Ожидается `200`, `Location: https://mail.ferrum.nuras.space/`, `404`.
Остальные сайты timetrack не пересоздаются: `--no-deps caddy` затрагивает
только Caddy; база, `poscenter`, `cashback`, `carwash`, `agentdesk` остаются
в сети `timetrack_timetrack` и работают.

### 7.2. Этап 2 — почтовая панель (добавляет сеть и хеш)

```bash
# 1) сеть для Caddy ↔ Ferrum и контейнеры Ferrum
docker network create ferrum_edge
mkdir -p /opt/ferrum
#   ferrum.compose.yml   -> /opt/ferrum/ferrum.compose.yml
#   app.env.example      -> /opt/ferrum/.env.app       (заполнить, chmod 600)
#   postgres.env.example -> /opt/ferrum/.env.postgres  (заполнить, chmod 600)
docker compose -f /opt/ferrum/ferrum.compose.yml up -d --no-build

# 2) хеш Basic Auth без открытого пароля в истории команд:
#    read -s не эхоит ввод, hash-password читает пароль из stdin
read -r -s -p 'Пароль Basic Auth: ' FERRUM_PASSWORD; echo
HASH=$(printf '%s\n' "$FERRUM_PASSWORD" | \
    docker exec -i timetrack-caddy caddy hash-password)
unset FERRUM_PASSWORD
[ "${HASH#\$2}" != "$HASH" ] || { echo 'hash-password не вернул bcrypt' >&2; exit 1; }
if grep -q '^FERRUM_BASIC_AUTH_HASH=' /opt/timetrack/.env 2>/dev/null; then
    sed -i "s|^FERRUM_BASIC_AUTH_HASH=.*|FERRUM_BASIC_AUTH_HASH=$HASH|" \
        /opt/timetrack/.env
else
    printf 'FERRUM_BASIC_AUTH_HASH=%s\n' "$HASH" >> /opt/timetrack/.env
fi
unset HASH
chmod 600 /opt/timetrack/.env

# 3) файлы этапа 2
#   ferrum-mail.caddy        -> /opt/timetrack/ferrum/ferrum-mail.caddy
#   timetrack-caddy.panel.yml -> /opt/timetrack/timetrack-caddy.panel.yml

# 4) пересоздать Caddy с обоими overlay (сеть + монтирование панели)
cd /opt/timetrack
docker compose -p timetrack -f docker-compose.prod.yml \
    -f timetrack-caddy.landing.yml -f timetrack-caddy.panel.yml \
    up -d --no-deps caddy

# 5) подключить фрагмент (повторно — без дубля) и перечитать конфиг
add_import 'import /etc/caddy/ferrum/ferrum-mail.caddy'
ferrum_imports                      # 2
docker exec timetrack-caddy caddy validate \
    --config /etc/caddy/Caddyfile --adapter caddyfile
docker exec timetrack-caddy caddy reload \
    --config /etc/caddy/Caddyfile --adapter caddyfile

# 6) проверки; пароль снова читается скрыто, в history его нет
curl -sS -o /dev/null -w '%{http_code}\n' https://mail.ferrum.nuras.space/
read -r -s -p 'Пароль Basic Auth: ' FERRUM_PASSWORD; echo
curl -sS -o /dev/null -w '%{http_code}\n' -u "owner:$FERRUM_PASSWORD" \
    https://mail.ferrum.nuras.space/api/v1/messages
curl -N -u "owner:$FERRUM_PASSWORD" https://mail.ferrum.nuras.space/api/v1/events
unset FERRUM_PASSWORD
```

Ожидается `401` без пароля на `/`, `/api/v1/messages`, `/api/v1/events`;
`200` с паролем; поток SSE остаётся открытым. Письмо, отправленное в ящик,
приходит событием `new_message`, как на стенде.

## 8. Откат: тоже по этапам

### 8.1. Сначала панель (лендинг обязан остаться живым)

```bash
cd /opt/timetrack
remove_import 'import /etc/caddy/ferrum/ferrum-mail.caddy'
ferrum_imports                      # 1 — остался только лендинг
docker exec timetrack-caddy caddy validate \
    --config /etc/caddy/Caddyfile --adapter caddyfile
docker exec timetrack-caddy caddy reload \
    --config /etc/caddy/Caddyfile --adapter caddyfile
curl -sS -o /dev/null -w '%{http_code}\n' https://ferrum.nuras.space/   # 200

# вернуть Caddy к этапу 1: без ferrum_edge и без монтирования панели
docker compose -p timetrack -f docker-compose.prod.yml \
    -f timetrack-caddy.landing.yml up -d --no-deps caddy
ferrum_imports                      # 1

# остановить Ferrum, сохранив БД, и убрать сеть
docker compose -f /opt/ferrum/ferrum.compose.yml down
ferrum_imports                      # 1 — лендинг не затронут
docker network rm ferrum_edge
```

`down` без `-v` сохраняет том `pg_data`; каталог `/opt/ferrum` можно оставить.
После шага `reload` лендинг отвечает `200` — это и есть критерий независимости
(на стенде проверено: `после отключения панели: лендинг | 200`).

### 8.2. Затем лендинг

```bash
cd /opt/timetrack
remove_import 'import /etc/caddy/ferrum/ferrum-landing.caddy'
ferrum_imports                      # 0
docker exec timetrack-caddy caddy validate \
    --config /etc/caddy/Caddyfile --adapter caddyfile
docker exec timetrack-caddy caddy reload \
    --config /etc/caddy/Caddyfile --adapter caddyfile

# вернуть базовый compose: без монтирований Ferrum
docker compose -p timetrack -f docker-compose.prod.yml up -d --no-deps caddy
```

После полного отката проверяются коды возврата обеих команд `up`/`down` и
фактическое состояние, а не только вывод:

```bash
ferrum_imports                          # 0
docker ps --filter name=timetrack-caddy --format '{{.Names}} {{.Status}}'
docker volume ls --format '{{.Name}}' | grep '^timetrack_caddy_'
```

Ожидается работающий `timetrack-caddy` в прежней сети и оба тома
`timetrack_caddy_data` / `timetrack_caddy_config`. При тестовом прогоне на
локальной копии (`ferrum_publish_test`) дополнительно проверяется, что не
осталось ни контейнеров, ни сетей, ни томов с меткой этого проекта и ни
объектов `ferrum-publish-caddy`, `ferrum_publish_*`.

Либо вернуть `Caddyfile.backup-<ts>` и сделать `validate` + `reload`. Сайты
timetrack при этом не перезапускаются, тома `/data` и `/config` сохраняются.
Каталог `/opt/timetrack/ferrum/` можно оставить: без строк `import` он ничего
не обслуживает.

## 9. Что не проверялось

* Выпуск сертификатов Let's Encrypt и реальные DNS-записи: на стендах Caddy
  работает с внутренним CA, публичные имена и сервер не менялись. Записи
  `A`/`AAAA` на `my-vps` не создавались и снаружи не проверялись.
* Последовательность публикации/отката проверена на локальной копии общего
  Caddy (`ferrum_publish_test`), но не на `my-vps`: туда ничего не загружалось
  и не перезапускалось.
* Загрузка образа на `my-vps` и запуск там: проверен локальный linux/amd64
  образ и compose-файлы, но не сам перенос по SSH.
* Docker DNS на сервере: локально `ferrum-app:3000` разрешается в сети
  `ferrum_edge` без `--add-host`; на сервере имя появится после запуска
  контейнера.
* Настоящий лендинг: использована существующая заглушка, дизайн не создавался.
* HTTP/2, лимиты, WAF и поведение под нагрузкой не воспроизводились.
* Синтетический IMAP — Dovecot с тестовым самоподписанным CA; реальный
  почтовый провайдер и его TLS-цепочка не проверялись.

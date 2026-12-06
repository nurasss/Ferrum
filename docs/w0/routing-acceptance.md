# Схема адресов Ferrum: закрытый предпросмотр на локальном nginx

Дата: `2026-12-05`. Область работ: только локальный стенд. Публичный DNS, `hosts`, сертификаты и действующий сервер не менялись; лендинг и форма входа не создавались. Этот прогон дополняет предыдущую проверку маршрутов ([раздел 9](#9-предыдущий-прогон-без-tls-и-без-пароля)): теперь та же схема поднята на настоящем nginx с HTTPS и Basic Auth.

Задача стенда: владелец может посмотреть почтовую панель по адресу, но посторонний — нет. Лендинг остаётся публичным. Это временный доступ к одному тестовому ящику; пользовательские аккаунты Ferrum — отдельная задача.

| Адрес | Назначение | Доступ |
| --- | --- | --- |
| `https://ferrum.nuras.space/` | будущий лендинг (заглушка) | публичный, без пароля |
| `https://ferrum.nuras.space/login` | короткая ссылка «Войти» → редирект на панель | публичный |
| `https://mail.ferrum.nuras.space/` | почтовая панель, `/api/v1/messages`, `/api/v1/events` | Basic Auth |

---

## 1. Стенд

Все компоненты изолированы и поднимаются одним скриптом [tests/check_preview_nginx.py](../tests/check_preview_nginx.py); основной Ferrum на `127.0.0.1:3000` во время прогона не останавливался и отвечал `200`.

| Компонент | Адрес | Как поднят |
| --- | --- | --- |
| Ferrum | `127.0.0.1:13000` | `cargo build --locked --target-dir target/preview`, бинарник `target/preview/debug/postern-w0.exe` |
| PostgreSQL | `127.0.0.1:15432` | `docker-compose.test.yml`, проект `ferrum_preview_test` |
| Dovecot | `127.0.0.1:11143` | там же, ящик `test@postern.local` |
| nginx | `127.0.0.1:18443` → `443` в контейнере | `docker run nginx:alpine`, `nginx/1.31.10`, конфиг [tests/preview/nginx.conf](../tests/preview/nginx.conf) |

Два виртуальных хоста живут в одном контейнере nginx, различаются по `server_name` (SNI). Ferrum остаётся на loopback хоста; контейнер доходит до него через псевдоним `ferrum-upstream` в своём `/etc/hosts`. Псевдоним получает только IPv4-адрес хоста (на этом Docker Desktop — `192.168.65.254`, скрипт определяет его сам). С `host-gateway` в `/etc/hosts` попадают и IPv4, и IPv6, и nginx тратил первую попытку на недоступный IPv6 (`[error] connect() ... Network unreachable`) — это было в первом прогоне и в итоговой конфигурации устранено: в логах последнего прогона ошибок нет. Порт `443` на хосте не занимался: публикуется `18443`, чтобы не мешать уже установленным сервисам. Поэтому адреса в проверках содержат `:18443`, а редирект `/login` указывает на канонический `https://mail.ferrum.nuras.space/` (443) — на настоящем сервере порт будет обычным.

## 2. Сертификат и TLS-клиент

* Тестовый CA `Ferrum Preview Test CA` и один сертификат с двумя SAN: `DNS:ferrum.nuras.space`, `DNS:mail.ferrum.nuras.space`, `IP:127.0.0.1`. Срок 30 дней. Лежит в `tests/preview/runtime/tls/` (генерируется заново при каждом прогоне, в git не добавлять).
* Проверочный клиент — Python `ssl` с `create_default_context(cafile=ca.pem)`, `check_hostname=True` и `CERT_REQUIRED`. Имена хостов подставляются в SNI, а TCP идёт на `127.0.0.1:18443`; DNS и `hosts` не используются.
* Отрицательные проверки доказывают, что доверие и проверка имени не «отключены»: чужое имя (`evil.example`) даёт `Hostname mismatch`, а без тестового CA — `self-signed certificate in certificate chain`.
* Браузер (Microsoft Edge под Playwright) запускался с `--ignore-certificate-errors-spki-list=<SPKI>`: доверие выдано ровно ключу тестового сертификата, а не глобальному `--ignore-certificate-errors`. Системное хранилище Windows не менялось (для него нужны права администратора). Имена хостов разрешались через `--host-resolver-rules=MAP <host> 127.0.0.1` без правки `hosts`.

## 3. Basic Auth на почтовом хосте

Временные учётные данные генерируются на каждый прогон (`secrets.token_urlsafe(9)`), пароль лежит в `tests/preview/runtime/htpasswd` (формат `apr1`, поддержан nginx) и печатается в `tests/preview/runtime/credentials.txt`. В прогоне `2026-12-05` пользователь — `owner`; пароль в отчёт не переносится, он есть в файле.

`auth_basic` объявлен на уровне `server` почтового хоста, поэтому закрыты **все** пути: страница панели, `/api/v1/messages` и `/api/v1/events`. Без учётных данных nginx отвечает `401` с `WWW-Authenticate: Basic realm="Ferrum preview"`, до Ferrum запрос не доходит. На хосте лендинга `auth_basic` нет, а `/api/` отдаёт `404`.

Ограничение честно: это один общий пароль на прокси, а не вход в Ferrum. Он не различает пользователей, не даёт сессий, выхода и аудита; при появлении авторизации в приложении `auth_basic` убирается.

## 4. Таблица фактических результатов

Прогон: `python tests/check_preview_nginx.py` → `17/17 checks passed`, код возврата `0`.

| # | Что проверялось | Ожидание | Факт | Итог |
| --- | --- | --- | --- | --- |
| 1 | `https://ferrum.nuras.space:18443/` без пароля | `200`, заглушка лендинга | `200`, маркер `data-test-marker="landing-placeholder"` | OK |
| 2 | `https://ferrum.nuras.space:18443/login` | `302` на почтовый хост | `302`, `Location: https://mail.ferrum.nuras.space/` | OK |
| 3 | `…/api/v1/messages` на лендинге | `404` | `404` | OK |
| 4 | `…/api/v1/events` на лендинге | `404` | `404` | OK |
| 5 | `https://mail.ferrum.nuras.space:18443/` без учётных данных | `401` + Basic-challenge | `401`, `Basic realm="Ferrum preview"` | OK |
| 6 | `/api/v1/messages` без учётных данных | `401` | `401`, тот же challenge | OK |
| 7 | `/api/v1/events` без учётных данных | `401` | `401`, тот же challenge | OK |
| 8 | `/` с учётными данными | `200`, HTML панели | `200`, заголовок `Ferrum — INBOX` | OK |
| 9 | `/api/v1/messages` с учётными данными | `200`, JSON-массив | `200`, JSON-массив | OK |
| 10 | `/api/v1/events` с учётными данными | `200`, `text/event-stream` | `200`, `Content-Type: text/event-stream` | OK |
| 11 | SSE после синтетического письма | `event: new_message` в открытом потоке | событие пришло, тема письма в `data`, переподключения нет | OK |
| 12 | TLS с тестовым CA | handshake + проверка имени | handshake OK, SAN `[ferrum.nuras.space, mail.ferrum.nuras.space]` | OK |
| 13 | TLS с именем `evil.example` | отказ проверки имени | `SSLCertVerificationError: Hostname mismatch` | OK |
| 14 | TLS без тестового CA (системные корни) | сертификат не принят | `SSLCertVerificationError: self-signed certificate in certificate chain` | OK |
| 15 | Браузер: лендинг | открывается без пароля | страница с маркером лендинга | OK |
| 16 | Браузер: панель с учётными данными | панель и SSE открылись | `title='Ferrum — W0 PoC'`, `SSE: подключено` | OK |
| 17 | Браузер: синтетическое письмо в открытой вкладке | строка появилась без перезагрузки | строк `1 → 2`, маркер `same-tab` сохранён, `navigations=1` | OK |

Проверка 17 — это и есть «в той же вкладке без перезагрузки»: до доставки в страницу записывался маркер `window.__previewMarker`, после появления строки он читался заново, а `performance.getEntriesByType('navigation').length` осталось равным `1`. Снимок вкладки для владельца: `tests/preview/runtime/panel-after-sse.png` (панель, статус `SSE: подключено`, оба тестовых письма).

Синтетические письма (`PREVIEW-SSE-*`, `PREVIEW-BROWSER-*`) кладутся в изолированный Dovecot через `doveadm save`; в основном экземпляре и его базе они не появляются.

## 5. Изменённые и добавленные файлы

| Файл | Что это |
| --- | --- |
| `tests/preview/nginx.conf` | **два HTTPS-хоста, TLS, Basic Auth, проксирование, настройки SSE** — главный артефакт для переноса на сервер |
| `tests/check_preview_nginx.py` | стенд целиком: сборка, запуск PostgreSQL/Dovecot/Ferrum, генерация CA и пароля, запуск nginx, HTTP/TLS-проверки, браузерная проверка, уборка |
| `tests/preview/runtime/` | генерируется прогоном: CA-ключ, сертификаты, `htpasswd`, `credentials.txt`, лог Ferrum, снимок панели. В git не добавлять |
| `docs/w0/routing-acceptance.md` | этот отчёт |

Существующий код Ferrum и `static/index.html` не менялись; предыдущий Python-прокси `tests/proxy/local_proxy.py` остаётся как быстрый вариант без TLS.

## 6. Команды воспроизведения (PowerShell, из корня проекта)

```powershell
# весь стенд: сборка в отдельный target-dir, PostgreSQL, Dovecot, Ferrum,
# nginx с HTTPS и Basic Auth, 17 проверок, затем уборка
python .\tests\check_preview_nginx.py

# то же, но стенд остаётся запущенным для просмотра (печатает адреса и
# команду остановки); на этой машине он сейчас в таком состоянии
python .\tests\check_preview_nginx.py --keep
```

Скрипт печатает временный логин и путь к файлу с паролем; сам пароль в stdout не выводится и лежит в `tests\preview\runtime\credentials.txt`.

Для этого запуска на Windows нужен **`openssl` в `PATH`** — он генерирует тестовый CA, сертификат и apr1-хеш пароля. В Git for Windows он лежит в `C:\Program Files\Git\usr\bin` и уже в `PATH` для Git Bash; если `openssl` не найден, скрипт останавливается до сборки с явным сообщением `openssl не найден в PATH`.

Отдельные запросы к уже поднятому стенду. Штатный `curl.exe` в Windows собран с Schannel: он не умеет `--cacert`, а тестовый CA в системном хранилище нет, поэтому curl здесь TLS-соединение не установит. Вместо него — режим опроса тем же строгим клиентом (CA + проверка имени):

```powershell
# коды ответов на уже запущенном стенде, без сборки и контейнеров
python .\tests\check_preview_nginx.py --probe
```

Вывод последнего прогона (`2026-12-05`):

```text
200 https://ferrum.nuras.space:18443/                 (заглушка лендинга)
302 https://ferrum.nuras.space:18443/login            Location: https://mail.ferrum.nuras.space/
404 https://ferrum.nuras.space:18443/api/v1/messages
401 https://mail.ferrum.nuras.space:18443/                 (без пароля)
401 https://mail.ferrum.nuras.space:18443/api/v1/messages  (без пароля)
401 https://mail.ferrum.nuras.space:18443/api/v1/events    (без пароля)
200 https://mail.ferrum.nuras.space:18443/                 (с паролем)
200 https://mail.ferrum.nuras.space:18443/api/v1/messages  (с паролем)
[probe] совпало 9/9; несовпадений: 0, ошибок соединения: 0
```

`--probe` — не отчёт «какие получились коды», а сверка с ожиданиями: он сравнивает код и точный `Location` у `/login`, печатает `OK` / `FAIL` / `ERR` и возвращает код:

| Код возврата | Что значит |
| --- | --- |
| `0` | все ожидания совпали |
| `1` | хотя бы одно HTTP-несовпадение (код или `Location`) |
| `2` | хотя бы одна ошибка соединения (порт закрыт, TLS, таймаут) — отказ HTTP отличается от недоступности |

Проверено на этом стенде: совпадающие ожидания → `0`; намеренно завышенное ожидание (`200` вместо фактического `404` на `/api/v1/messages` лендинга) → `FAIL ... код 404, ожидался 200` и `1`; опрос выключенного порта `18999` → девять `ERR ... ошибка соединения` и `2`.

Если нужен именно curl (например, на Linux-сервере с OpenSSL-сборкой), те же запросы выглядят так:

```bash
curl --cacert tests/preview/runtime/tls/ca.pem \
  --resolve mail.ferrum.nuras.space:18443:127.0.0.1 \
  -u owner:<пароль> https://mail.ferrum.nuras.space:18443/api/v1/messages

curl -N --cacert tests/preview/runtime/tls/ca.pem \
  --resolve mail.ferrum.nuras.space:18443:127.0.0.1 \
  -u owner:<пароль> https://mail.ferrum.nuras.space:18443/api/v1/events
```

Без `--keep` стенд убирает за собой сам (контейнеры, процесс Ferrum, тома). С `--keep` он остаётся поднятым, а скрипт печатает адреса и команду остановки. Пока стенд жив, панель открывается по `https://mail.ferrum.nuras.space:18443/` после добавления тестового CA в браузер или после `--ignore-certificate-errors-spki-list` (как в проверке); без этого браузер покажет предупреждение о сертификате.

## 7. Границы проверки

Что **не** проверялось и почему:

1. **Публичный DNS и боевой сервер.** `ferrum.nuras.space` / `mail.ferrum.nuras.space` разрешались только внутри проверочного клиента и браузера; записи A/AAAA и сертификаты на сервере владельца не трогались.
2. **Порт 443.** nginx опубликован на `18443`, чтобы не занимать стандартный порт и не мешать другим сервисам. Редирект `/login` указывает на `https://mail.ferrum.nuras.space/` без порта — на сервере он совпадёт с реальным адресом.
3. **Авторизация в приложении.** Её по-прежнему нет (раздел 8). Basic Auth — мера прокси, один общий пароль; пользовательских аккаунтов, сессий и выхода нет.
4. **Доверие CA в системном хранилище.** Тестовый CA не устанавливался в Windows (нужны права администратора). Строгая проверка `CA + имя хоста` выполнена Python-клиентом; браузер доверяет конкретному ключу через `--ignore-certificate-errors-spki-list`, а вход выполняет штатным `http_credentials` с `origin`, привязанным к `https://mail.ferrum.nuras.space:18443` (без подстановки заголовка `Authorization` вручную). Этого достаточно: `fetch('/api/v1/messages')` и `EventSource('/api/v1/events')` получают `200`, SSE подключается.
5. **HTTP/2, WAF/CDN, лимиты, бэкапы.** Не воспроизводились; для SSE проверено главное — отсутствие буферизации на nginx (`proxy_buffering off`, `proxy_cache off`).
6. **Почтовый трафик.** Ящик заполнялся синтетическими письмами через `doveadm`; реальный IMAP-сервер владельца не использовался.
7. В консоли браузера остался один `404` на статический ресурс лендинга (у заглушки нет favicon); на проверки он не влияет.

## 8. Блокер перед публичным открытием: авторизации в Ferrum нет

`list_messages_handler` и `sse_events_handler` не проверяют пользователя, сессию или токен — они берут `mailbox_id` из состояния процесса. Значит любой, кто достучится до Ferrum в обход прокси, увидит ящик. Basic Auth на nginx закрывает публичный адрес, но:

* пароль один на всех, его нельзя отозвать у одного человека;
* он не защищает Ferrum, если тот слушает не только loopback;
* при появлении второго ящика или пользователя схема не масштабируется.

Поэтому `mail.ferrum.nuras.space` открывается только так — за прокси с паролем и с `HTTP_BIND=127.0.0.1`. Сам Ferrum в интернет не выставляется, пока в нём не появится вход.

## 9. Что адаптировать, когда станет известен прокси на сервере

Основа переноса — [tests/preview/nginx.conf](../tests/preview/nginx.conf), он написан как обычный серверный конфиг, а не как заглушка. Меняется немного:

| В конфиге | Сейчас на стенде | На сервере |
| --- | --- | --- |
| `upstream ferrum_app` | `ferrum-upstream:13000` (псевдоним loopback хоста) | `127.0.0.1:3000` (или адрес, где реально слушает Ferrum) |
| `listen 443 ssl` | публикуется как `18443` | `listen 443 ssl;` + `http2 on;` (в nginx ≥ 1.25) |
| `ssl_certificate*` | пути в `/etc/nginx/tls/` из `tests/preview/runtime` | сертификаты ACME для обоих имён (один с двумя SAN либо два) |
| `auth_basic*` | общий пароль на время теста | убрать, когда появится вход в Ferrum; до тех пор — пароль из файла с правами `640` |
| `location = /login` | редирект на `https://mail.ferrum.nuras.space/` | тот же редирект, пока форма входа не готова |
| `root /srv/landing` | заглушка из `tests/proxy/landing.html` | каталог с настоящим лендингом |
| `server_name` | оба имени | те же имена, плюс `listen [::]:443` при IPv6 |

Если на сервере окажется не nginx:

* **Apache**: `VirtualHost *:443` + `SSLEngine on`, `AuthType Basic`/`AuthUserFile`, `ProxyPass / http://127.0.0.1:3000/`, для SSE — `ProxyPass` без `flushpackets`-буферизации, `SetEnv proxy-sendchunked 1`;
* **Caddy**: два блока `site` с автоматическим TLS, `basic_auth` с bcrypt-хешем, `reverse_proxy 127.0.0.1:3000` (Caddy не буферизует поток по умолчанию);
* **Traefik**: два `router` по `Host(...)`, middleware `basicauth` на почтовом, сервис с `passHostHeader`, TLS через файловый или ACME-провайдер.

Логика одна и та же в любом варианте: `ferrum.*` — только статика и редирект `/login`, `404` на `/api/`; `mail.*` — проксирование в Ferrum с выключенной буферизацией и Basic Auth целиком на хост.

## 10. Что нужно узнать о сервере перед размещением

1. **Какой прокси обслуживает 80/443:** nginx, Apache, Caddy, Traefik или панель (ISPmanager/Plesk)? Версия, каталог конфигов, доступ к перезагрузке.
2. **Сертификаты:** кто выпускает (ACME через certbot/Caddy или панель), один сертификат с двумя SAN или два, какой challenge доступен (HTTP-01, TLS-ALPN-01, DNS-01), кто управляет DNS `nuras.space`.
3. **Где слушает Ferrum:** адрес и порт, пользователь, автозапуск (systemd/Docker), как переживает перезагрузку.
4. **SSE:** нет ли перед сервером CDN/WAF, которые буферизуют поток; хватает ли `proxy_read_timeout`.
5. **Ресурсы:** диск под PostgreSQL и кеш писем, память, трафик, место под логи.
6. **Бэкапы:** куда складывать дампы БД, как обновлять бинарник без простоя, кто получает уведомления об ошибках.
7. **Лендинг:** каталог файлов, кто публикует, нужен ли отдельный путь под ассеты.

## 11. my-vps: доступ на момент обследования

Обследование сервера не состоялось: SSH-ключ, указанный в `~/.ssh/config` для алиаса `my-vps`, на этой машине отсутствует. Точная ошибка без секретов:

```text
no such identity: /c/Users/bakda/.ssh/vps_pos_timetrack_key: No such file or directory
ubuntu@194.238.42.177: Permission denied (publickey,password).
```

Что при этом установлено точно (соединение состоялось, менялись только флаги клиента):

| Проверка | Результат |
| --- | --- |
| Алиас `my-vps` | `HostName 194.238.42.177`, `User ubuntu`, порт 22, `StrictHostKeyChecking yes` |
| SSH-демон | отвечает, key exchange проходит |
| Ключ хоста | `194.238.42.177 is known and matches the ED25519 host key` (`known_hosts`) |
| `IdentityFile` из конфига | файла `~/.ssh/vps_pos_timetrack_key` нет |
| Другой ключ на диске | `id_ed25519_vps` предложен серверу явно → `Permission denied (publickey,password)` — к этому хосту он не подходит |
| Методы сервера | `publickey,password`; `BatchMode` без пароля → отказ |
| Что изменено на сервере | ничего: ни одна команда не выполнилась |

Алиас `vps` в том же конфиге ведёт на другой адрес (`root@89.126.195.171`) и на нём `Connection timed out` — это не `my-vps`.

Чтобы продолжить, нужен ключ `vps_pos_timetrack_key` (или другой ключ/пароль, добавленный в `authorized_keys` на `my-vps`). По содержимому `authorized_keys` можно будет судить о доступе: инвентаризация ниже (раздел 12) выполняется одной командой без sudo.

## 12. Инвентаризация сервера: что будет запрошено

Готовый сценарий только для чтения, чтобы после восстановления доступа получить факты за один проход: `cat /etc/os-release`, `uname -srm`, `free -h`, `nproc`, `df -h /`, `ss -ltnp` (кто на 80/443), `ps -eo pid,user,cmd | grep -Ei 'nginx|caddy|apache|httpd|traefik'`, `systemctl status <прокси>`, `ls -la /etc/nginx/sites-enabled /etc/nginx/conf.d`, `grep -r 'nuras.space' /etc/nginx`, `nginx -v`, `nginx -T | grep -n 'server_name'`, а для сертификатов — только `-subject`, `-ext subjectAltName` и `-dates` (без вывода ключей, паролей и `.env`).

## 13. Предыдущий прогон: без TLS и без пароля

До этого та же схема проверялась минимальным Python-прокси `tests/proxy/local_proxy.py` на `127.0.0.1:18080`: маршруты и SSE работали (`9/9`), но не было ни HTTPS, ни закрытия панели. Тот прогон показал главное про приложение: панель обязана открываться с того же имени, что API и SSE, потому что в `static/index.html` пути относительные (`fetch('/api/v1/messages')`, `new EventSource('/api/v1/events')`), а CORS в Ferrum не настроен. Вывод не изменился и подтверждён текущим стендом.

# Ferrum — W0 PoC

Минимальный сквозной срез W0:
`Dovecot (IMAP IDLE) → Rust (axum + sqlx + async-imap) → PostgreSQL → SSE → браузер`

## Запуск в PowerShell (из каталога проекта)

1. Запустите PostgreSQL и Dovecot (порты привязаны только к `127.0.0.1`):
   ```powershell
   docker compose up -d
   docker compose ps
   ```

2. Скопируйте файл переменных окружения (опционально, значения по умолчанию совпадают с `.env.example`):
   ```powershell
   Copy-Item .env.example .env
   ```

3. Запустите Rust-сервис:
   ```powershell
   cargo run
   ```

4. Откройте в браузере `http://127.0.0.1:3000/`.

5. Доставьте тестовое письмо в `INBOX` через `doveadm save`:
   ```powershell
   @"
   From: Alice <alice@example.com>
   To: test@postern.local
   Subject: Test W0 $(Get-Date -Format o)
   Message-ID: <w0-$([guid]::NewGuid())@postern.local>
   Date: $([DateTimeOffset]::UtcNow.ToString("r"))

   Hello from Dovecot!
   "@ | docker compose exec -T dovecot doveadm save -u test@postern.local -m INBOX
   ```

6. Проверьте сохранённые метаданные в PostgreSQL:
   ```powershell
   docker compose exec -T postgres psql -U postern -d postern_w0 -c "SELECT id, uidvalidity, uid, subject, from_addr, received_at FROM messages ORDER BY id DESC LIMIT 10;"
   ```

## Воспроизводимая сквозная проверка (изолированное окружение)

Запускается на отдельных портах (`15432`, `11143`, `13000`) и в отдельных томах Docker Compose (`ferrum_e2e`), поэтому не затрагивает основную БД и письма:

```powershell
python .\tests\e2e_w0.py
```

Для проверки первичной синхронизации 10 000 писем в изолированном окружении (`ferrum_10k`):

```powershell
python .\tests\e2e_10k.py
```

Для ступенчатого замера ёмкости на 100 / 500 / 1 000 одновременно подключённых ящиков (`ferrum_capacity`, требуется запущенный Docker Desktop, Rust/Cargo и Python 3):

```powershell
python .\tests\e2e_capacity.py
```

Отдельный запуск локального IMAP-стенда вручную:

```powershell
cargo run --bin imap-bench-server
```

Для проверки implicit TLS (порт `993`, доверенный/недоверенный CA, проверка имени сервера в SAN) в изолированном окружении (`ferrum_tls`):

```powershell
python .\tests\e2e_tls.py
```

### Локальная репетиция (синтетические ящики)

Последовательная проверка трёх профилей на локальном TLS-стенде: два валидных синтетических ящика и один с неверным паролем (ожидаемый код `1`). Отчёт по умолчанию пишется в отдельный файл, поэтому обычный запуск репетиции не может затереть результат внешнего прогона:

```powershell
python .\tests\check_external_mailboxes.py --local-rehearsal
```

Создаёт файл: `tests\local_rehearsal_check_report.json`. Явный `--report PATH` имеет приоритет в обоих режимах.

### Проверка трёх внешних ящиков (`--profiles`)

Файл из ровно трёх профилей без секретов: логин — через `user_env`, пароль — только через `pass_env` (поле `pass` отклоняется с кодом 2, его значение не выводится). Три профиля должны быть тремя разными ящиками: одинаковые сервер, порт и логин под разными метками считаются повтором, а три разных аккаунта у одного провайдера разрешены. Метки должны быть непустыми и уникальными. Все входные данные проверяются до сборки, запуска Docker и записи отчёта; при ошибке сообщение указывает профиль и поле, а ранее сохранённый отчёт не изменяется.

```json
[
  { "label": "provider-a-main", "host": "imap.example.com", "port": 993, "tls": true, "user_env": "FERRUM_IMAP_A_USER", "pass_env": "FERRUM_IMAP_A_PASS" },
  { "label": "provider-a-second", "host": "imap.example.com", "port": 993, "tls": true, "user_env": "FERRUM_IMAP_B_USER", "pass_env": "FERRUM_IMAP_B_PASS" },
  { "label": "provider-b-main", "host": "imap.other.example", "port": 993, "tls": true, "user_env": "FERRUM_IMAP_C_USER", "pass_env": "FERRUM_IMAP_C_PASS" }
]
```

Одна команда запуска из PowerShell (из корня проекта, переменные окружения заданы в текущей сессии):

```powershell
python .\tests\check_external_mailboxes.py --profiles .\profiles.external.json
```

Создаёт файл: `tests\external_check_report.json` (путь по умолчанию режима `--profiles`, совместим с прежним поведением). Явный `--report PATH` переопределяет его.

| Режим | Команда из корня проекта | Файл отчёта по умолчанию |
| --- | --- | --- |
| Внешние профили (`--profiles`) | `python .\tests\check_external_mailboxes.py --profiles .\profiles.external.json` | `tests\external_check_report.json` |
| Локальная репетиция (`--local-rehearsal`) | `python .\tests\check_external_mailboxes.py --local-rehearsal` | `tests\local_rehearsal_check_report.json` |

В отчёт (путь по умолчанию — по режиму, см. таблицу выше; `--report PATH` имеет приоритет, запись атомарная) попадают режим запуска (локальная репетиция или внешние профили) и по каждому профилю: метка, статус, последний подтверждённый этап, время до IDLE при успехе и краткая причина без ANSI-кодов и секретов при отказе.

Коды завершения:

| Код | Значение |
|---|---|
| 0 | Все три разных профиля дошли до IDLE |
| 1 | Проверка выполнена, но хотя бы один ящик не дошёл до IDLE |
| 2 | Ошибка входных данных (сборка, Docker и запись отчёта не запускались) |

Тесты инструмента через `main()` (без Docker и сети, во временном каталоге): `python .\tests\test_check_external_mailboxes.py` (30 тестов).

## Аутентификация IMAP: сейчас и в W1

| Возможность | Сейчас (W0) | Запланировано (W1) |
| --- | --- | --- |
| `IMAP LOGIN` через implicit TLS `993` | Да. `build_tls_connector()` в `src/main.rs` всегда загружает корни `webpki-roots` и дополнительно добавляет в тот же `RootCertStore` все PEM-сертификаты из файла `IMAP_TLS_CA_CERT` (клиентский сертификат не используется); проверяется имя сервера — `IMAP_TLS_SERVER_NAME`, иначе `IMAP_HOST`. Без TLS соединение разрешено только к loopback | Остаётся как запасной путь |
| `AUTHENTICATE XOAUTH2` (OAuth 2.0) | Нет | Да: Gmail и Microsoft 365 без пароля приложения |
| Пароль приложения Gmail | Да, обычным `IMAP_PASS` (нужна 2-Step Verification; администратор Workspace может запретить) | Не требуется, если включён `XOAUTH2` |
| Exchange Online / Microsoft 365 | Не подходит: basic auth для IMAP отключён Microsoft, нужен `XOAUTH2` | Да |

`OAuth` для Gmail **не обязателен** для IMAP: при подходящих настройках аккаунта (включённая 2-Step Verification, пароли приложений разрешены, для Workspace — разрешены администратором) Google допускает вход `LOGIN` с 16-символьным паролем приложения. Внешний прогон Ferrum с реальным ящиком Gmail ещё ожидается — в отчётах W0 его пока нет. Справка: [пароли приложений Google](https://support.google.com/accounts/answer/185833), [IMAP/POP/SMTP для Gmail](https://developers.google.com/workspace/gmail/imap/imap-smtp), [XOAUTH2](https://developers.google.com/workspace/gmail/imap/xoauth2-protocol), [отключение basic auth в Exchange Online](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-basic-authentication-exchange-online), [IMAP/POP в Exchange Online](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/pop3-and-imap4/pop3-and-imap4).

## Пример конфигурации внешнего тестового ящика (заполнители)

Локальный Dovecot (plain IMAP на loopback):

```env
DATABASE_URL=postgres://postern:postern_dev_password@127.0.0.1:5432/postern_w0
IMAP_HOST=127.0.0.1
IMAP_PORT=1143
IMAP_TLS=false
IMAP_USER=test@postern.local
IMAP_PASS=testpass123
HTTP_BIND=127.0.0.1:3000
```

Внешний IMAP на порту `993` (для внешнего хоста TLS включается по умолчанию, `IMAP_USER` и `IMAP_PASS` обязательны):

```env
DATABASE_URL=postgres://postern:postern_dev_password@127.0.0.1:5432/postern_w0
IMAP_HOST=imap.example.com
IMAP_PORT=993
IMAP_TLS=true
IMAP_USER=user@example.com
IMAP_PASS=<app-password-or-secret>
HTTP_BIND=127.0.0.1:3000
```


## Письма подтверждения: AUTH_TOKEN_SECRET и очередь (outbox)

Встроенного значения нет. Без явно заданного ключа (минимум 32 байта) регистрация отвечает `503`, воркер очереди не отправляет письма.

Создать ключ и сохранить в `.env` (его читает `dotenvy`; значение не печатается ни в консоль, ни в лог). PowerShell:

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Fill($b); Add-Content -Path .env -Encoding ascii -Value ("AUTH_TOKEN_SECRET=" + (($b | ForEach-Object { $_.ToString('x2') }) -join ''))
```

В Linux/контейнере: `echo "AUTH_TOKEN_SECRET=$(openssl rand -hex 32)" >> .env.app && chmod 600 .env.app`. `.env` не коммитить. Ключ должен быть одинаковым у всех процессов и сохраняться между перезапусками: при смене ключа уже выданные токены не совпадут с сохранёнными хешами, и письма не уйдут (см. ниже), пока не вернуть прежний ключ.

Как работает очередь (несколько процессов, одна PostgreSQL):

- Резервация: короткая транзакция `FOR UPDATE SKIP LOCKED` ставит `lease_owner` / `lease_expires_at` (`OUTBOX_LEASE_MS`) и коммитится до SMTP.
- Токен = HMAC-SHA-256(ключ, user_id ‖ nonce) (крейт `hmac`); перед отправкой его SHA-256 сверяется с `email_verification_tokens`. При несовпадении письмо не отправляется, `sent_at` не ставится, в `last_error` и в лог пишется только причина (без адреса и токена), задание повторится позже.
- `sent_at`, перенос повтора и снятие резервации выполняются только при `lease_owner = <свой> AND lease_expires_at > now()`.
- Если процесс упал до SMTP, другой подбирает задание после истечения резервации.
- Окно повторной доставки: SMTP принял письмо, но процесс упал (или резервация истекла) до записи `sent_at`. Тогда задание снова станет доступным и письмо уйдёт второй раз (доставка «минимум один раз»). Обычная параллельная работа дублей не даёт.

Проверка (нужен Docker): `python .\tests\test_w1_outbox_multiworker.py`.

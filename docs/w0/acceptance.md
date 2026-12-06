# Акт технической готовности этапа W0 (Ferrum)

Дата составления: `2026-12-05`.  
Основание: раздел 17 («Критерии приёмки — W0») исходного ТЗ.  
Итог: **W0 технически реализован на локальных и изолированных стендах; для перевода в статус «принято» остаются прогон на 3 выделенных внешних IMAP-ящиках и утверждение `ADR-W1…W6` владельцем.**

---

## 1. Сводная таблица критериев приёмки W0 (раздел 17 ТЗ)

| Критерий W0 (разд. 17 ТЗ) | Статус | Доказательство (источник) | Команда воспроизведения (PowerShell) | Остаток работы |
| --- | --- | --- | --- | --- |
| Подключение по IMAP к **локальному Dovecot** | **Выполнено** | **Свежий запуск:** [e2e_w0.py](../../tests/e2e_w0.py) (`ALL ISOLATED W0 E2E CHECKS PASSED!`), [e2e_10k.py](../../tests/e2e_10k.py) (`10,000-MESSAGE W0 SYNC CHECK PASSED!`). **Чтение кода:** [src/main.rs](../../src/main.rs) (`sync_and_idle_once`, `run_imap_session_loop`). | `python .\tests\e2e_w0.py` | Нет. |
| Подключение по IMAP к **трём тестовым (внешним) ящикам** | **Частично** (инструмент готов и проверен, внешние аккаунты не прогнаны) | **Свежий запуск:** `python -m unittest discover -s tests -v` — `Ran 30 tests ... OK`, включая регрессию на сохранность внешнего отчёта (см. раздел 2). **Свежий запуск репетиции:** `python .\tests\check_external_mailboxes.py --local-rehearsal` без `--report` — `exit_code = 1` (два валидных синтетических ящика в `idle`, один с неверным паролем), внешний файл не изменён (SHA-256 до и после совпал). **Чтение кода:** воркер поддерживает `IMAP LOGIN` через TLS; `XOAUTH2` — W1. | `python .\tests\check_external_mailboxes.py --profiles .\profiles.external.json` | Владельцу подтвердить прогон на 3 выделенных внешних аккаунтах (раздел 3); `OAuth2 + XOAUTH2` — W1. |
| Синхронизация **10 000 писем** в PostgreSQL | **Выполнено** | **Свежий запуск:** [e2e_10k.py](../../tests/e2e_10k.py) — `10 000` писем синхронизированы за `4.27` с, `missing=0`, `extra=0`, `uid_duplicates=0`, письмо `#10001` доставлено однократно, top-200 в DOM/API/БД совпал (`first=10001`, `last=9802`). | `python .\tests\e2e_10k.py` | Нет для W0 (партиционирование `messages` — на W2+ при десятках миллионов строк). |
| Новое письмо доходит до браузера по **SSE за 5 секунд или быстрее** | **Выполнено** | **Свежий запуск:** [e2e_w0.py](../../tests/e2e_w0.py) — латентности `[1657.0, 1734.0, 1640.0]` мс (`≤ 5 000` мс), смена `UIDVALIDITY` и `Lagged + 500 Retry`. **Сохранённый результат стенда:** [experiment_cross_process_sse.py](../../tests/experiment_cross_process_sse.py) — `0.859–0.890` с через `PostgreSQL LISTEN/NOTIFY` между 2 процессами. | `python .\tests\e2e_w0.py` | В W1 добавить `Last-Event-ID` для докачки событий и лимит потоков SSE на пользователя. |
| Замеры ёмкости (соединения и память) на **1 000 фиктивных ящиков** | **Выполнено** | **Сохранённый отчёт:** [capacity_results.json](../../tests/capacity_results.json) (стенд [e2e_capacity.py](../../tests/e2e_capacity.py) + `imap-bench-server`): `1 000` отдельных ящиков в БД, `1 000` `IDLE`-сессий, `time_to_ready = 1.52` с, `ws_steady = 41.55 MiB` (`delta = 31.17 MiB`, `31.92 KiB/ящик`), `private_steady = 34.04 MiB`, `latency = 828–875` мс, `0` ошибок подключения. | `python .\tests\e2e_capacity.py` | На W1/W2 перепроверить потребление с реальным TLS и телами писем. |
| Приняты **ADR-W1…W6** | **На утверждении владельца** (`предложено`) | **Чтение документа:** [architecture-decisions.md](./architecture-decisions.md) содержит все 6 ADR и замеры экспериментов [experiment_adr_w3.py](../../tests/experiment_adr_w3.py), [experiment_lease.py](../../tests/experiment_lease.py), [experiment_cross_process_sse.py](../../tests/experiment_cross_process_sse.py). | — (решение владельца) | Статус меняет только владелец (раздел 4). |
| Подготовлен **отчёт по требованиям Google** | **Выполнено** | **Чтение документа:** [google-gmail.md](./google-gmail.md) — проверены область `https://mail.google.com/`, режим `Testing` (`100` пользователей, `refresh_token` `7` дней), верификация приложения, `CASA` и правила `Limited Use`. | — (документ) | Владельцу решить стратегию запуска Gmail в W1/W2 и запросить котировки лабораторий CASA. |

---

## 2. Воспроизводимость из PowerShell (рядом с работающим Ferrum)

1. **Свежие запуски текущей проверки:**
   - `cargo fmt --check`: код возврата `0`.
   - `cargo test --locked`: код возврата `0` (`9 passed; 0 failed` в [src/main.rs](../../src/main.rs)).
   - `python -m unittest discover -s tests -v`: код возврата `0` (`Ran 30 tests in 4.272s OK`). Из них регрессия `TestDefaultReportPaths` через `main()` во временном каталоге подтверждает: запуск `--local-rehearsal` без `--report` оставляет внешний отчёт побайтово неизменным и создаёт отдельный локальный JSON, а явный `--report` побеждает в обоих режимах (сеть подменена заглушкой).
   - Настоящая локальная TLS-репетиция без `--report`: `python .\tests\check_external_mailboxes.py --local-rehearsal`, код возврата `1` (ожидаемо: один профиль с неверным паролем). Стадии: `idle` (0.62 с), `http_ready` + `AUTHENTICATIONFAILED`, `idle` (4.58 с). Отчёт создан в `tests\local_rehearsal_check_report.json` (`mode = "local_rehearsal"`, `exit_code = 1`). SHA-256 `tests\external_check_report.json` до и после запуска совпал: `8274d73d9c2650cf773e14f9db93a228605b646e867ecf4a15503235cebbb8c8`.
   - `python .\tests\e2e_w0.py`: код возврата `0` (`ALL ISOLATED W0 E2E CHECKS PASSED!`, сборка изолирована в `CARGO_TARGET_DIR` / `target/test-e2e`).
   - `python .\tests\e2e_10k.py` (после `e2e_w0.py`, общие порты): первый запуск завершился с кодом `101` (`os error 5` при замене занятого `target\debug\postern-w0.exe` работающим процессом Ferrum). После перевода сборки в [e2e_10k.py](../../tests/e2e_10k.py) на `CARGO_TARGET_DIR` (`target/test-e2e`) повторный запуск завершился с кодом `0` (`10,000-MESSAGE W0 SYNC CHECK PASSED!`).
2. **Сохранённые результаты изолированных стендов (сверены команды и артефакты):**
   - Ёмкость `1 000` ящиков: [capacity_results.json](../../tests/capacity_results.json), команда `python .\tests\e2e_capacity.py`.
   - Аренда ящика (`FR-SYN-W02`) и гонка `reconcile_uidvalidity()`: [architecture-decisions.md](./architecture-decisions.md), команда `python .\tests\experiment_lease.py`.
   - Межпроцессный SSE (`LISTEN/NOTIFY`) и восстановление после разрыва: [architecture-decisions.md](./architecture-decisions.md), команда `python .\tests\experiment_cross_process_sse.py --runs 2`.

---

## 3. Внешняя приёмка: три выделенных ящика

### 3.1 Что означает поле `mode` в отчёте

* `"mode": "external_profiles"` — это запуск с `--profiles <файл>` (ровно три профиля, каждый — отдельный ящик и отдельная временная БД `postern_ext_1..3`). Значение пишется автоматически в отчёте.
* `"mode": "local_rehearsal"` — это запуск с `--local-rehearsal` на синтетических ящиках. Он проверяет сам инструмент (TLS, изоляция `pass_env`, маскирование секретов, отчёт), но **не закрывает** критерий внешней приёмки.

### 3.2 Пути отчётов по умолчанию (не пересекаются)

| Режим | Копируемая команда (PowerShell, из корня проекта) | Создаваемый файл |
| --- | --- | --- |
| Внешние профили, `--profiles` | `python .\tests\check_external_mailboxes.py --profiles .\profiles.external.json` | `tests\external_check_report.json` |
| Локальная репетиция, `--local-rehearsal` | `python .\tests\check_external_mailboxes.py --local-rehearsal` | `tests\local_rehearsal_check_report.json` |

Явный `--report PATH` имеет приоритет в обоих режимах. Обычный запуск репетиции больше не может затереть результат внешнего прогона — это закреплено регрессионным тестом.

### 3.3 Как закрывается критерий

1. Владелец подтверждает, что в прогоне использованы **три выделенных внешних аккаунта** (не синтетические и не локальный Dovecot).
2. Файл `tests\external_check_report.json` подтверждает прогон: `"mode": "external_profiles"`, `"exit_code": 0` и ровно три результата с `"status": "ok"` и `"last_stage": "idle"`.
3. Для локальной работы используются только синтетические аккаунты (`--local-rehearsal`); их результат не считается выполнением критерия.

### 3.4 Аутентификация: что работает сейчас и что запланировано

| Возможность | Сейчас (W0) | Запланировано (W1) |
| --- | --- | --- |
| `IMAP LOGIN` через implicit TLS `993` | **Да.** `build_tls_connector()` грузит корни `webpki-roots` и добавляет в тот же `RootCertStore` все PEM из `IMAP_TLS_CA_CERT` (клиентский сертификат не используется); имя сервера — `IMAP_TLS_SERVER_NAME`, иначе `IMAP_HOST`; без TLS — только loopback | Сохраняется как резервный путь |
| `AUTHENTICATE XOAUTH2` (OAuth 2.0) | **Нет** | **Да** — вход по access token, без пароля приложения |
| Gmail: пароль приложения (16 символов) | **Да**, обычным `IMAP_PASS`; требуется 2-Step Verification, администратор Workspace может запретить | Не требуется при включённом `XOAUTH2` |
| Exchange Online / Microsoft 365 | **Не подходит:** Microsoft отключила basic auth для IMAP, нужен `XOAUTH2` | **Да** |

* `OAuth` для Gmail **не обязателен** для IMAP: при подходящих настройках аккаунта (2-Step Verification включена, пароли приложений разрешены, в Workspace — не запрещены администратором) Google допускает вход `LOGIN` через TLS с 16-символьным паролем приложения. `OAuth 2.0 + XOAUTH2` нужен для сценариев без пароля приложения и для публичного верифицированного приложения (область `https://mail.google.com/`).
* **Внешний прогон Ferrum с реальным ящиком Gmail ещё ожидается:** в отчётах W0 такого результата нет, ящики Gmail в таблице ниже пока не заполнены.
* Справка: [пароли приложений Google](https://support.google.com/accounts/answer/185833), [IMAP/POP/SMTP для Gmail](https://developers.google.com/workspace/gmail/imap/imap-smtp), [SASL XOAUTH2](https://developers.google.com/workspace/gmail/imap/xoauth2-protocol), [переход Google Workspace на OAuth](https://knowledge.workspace.google.com/admin/sync/transition-from-less-secure-apps-to-oauth).
* Справка Microsoft: [отключение basic authentication в Exchange Online](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-basic-authentication-exchange-online), [POP и IMAP в Exchange Online](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/pop3-and-imap4/pop3-and-imap4).

| Профиль (метка) | Провайдер | Текущий способ входа (`W0`) | Работа `W1` | Дата проверки | Результат входа в `IDLE` |
| --- | --- | --- | --- | --- | --- |
| `<external-1>` | `<заполнить>` | `LOGIN через TLS` (пароль приложения) | `XOAUTH2` | `<YYYY-MM-DD>` | `<ожидает прогона>` |
| `<external-2>` | `<заполнить>` | `LOGIN через TLS` (пароль приложения) | `XOAUTH2` | `<YYYY-MM-DD>` | `<ожидает прогона>` |
| `<external-3>` | `<заполнить>` | `LOGIN через TLS` (пароль приложения) | `XOAUTH2` | `<YYYY-MM-DD>` | `<ожидает прогона>` |

---

## 4. Сверка ADR-W1…W6 (все со статусом «предложено»)

Статус каждого ADR меняет только владелец. До его явного решения все шесть остаются в статусе `предложено`; разработчик их не утверждает.

* **ADR-W1 (состав сервисов):** один процесс `api + mail-worker` для альфы W1 с отдельным `render-origin`; по умолчанию `MAILBOX_LEASE=false` (один воркер без аренды), а при `MAILBOX_LEASE=1` защита от устаревшей записи доказана на одном ящике через `assert_lease_in_tx` в `reconcile_uidvalidity()` и `sync_new_uids()`. *От владельца:* утвердить старт W1 с одним процессом и отдельным доменом `render-origin`.
* **ADR-W2 (хостинг и регион):** один облачный регион с управляемыми PostgreSQL и S3 для закрытой альфы. *От владельца:* выбрать юрисдикцию/страну, целевую аудиторию и наличие юрлица/ИП.
* **ADR-W3 (очередь и события):** `outbox_ops` в PostgreSQL (`FOR UPDATE SKIP LOCKED`) + `PostgreSQL LISTEN/NOTIFY` для межпроцессного SSE вместо Redis/NATS на W1. *От владельца:* подтвердить отказ от отдельного брокера на альфе.
* **ADR-W4 (хранение и шифрование):** режим «кеш» по умолчанию (тела в S3 с TTL `30` дней) + envelope-шифрование секретов. *От владельца:* подтвердить политику «кеш `30` дней» по умолчанию.
* **ADR-W5 (реальное время):** односторонний `SSE` (`EventSource`) + `REST`; сейчас подтверждено восстановление списка из PostgreSQL через `GET /api/v1/messages` (по `resync`, `Lagged`, реконнекту SSE и `pg_listener_reconnected`), а докачка пропущенных событий по `Last-Event-ID` запланирована на W1. *От владельца:* подтвердить `SSE + REST` вместо WebSocket.
* **ADR-W6 (открытие кода):** закрытый репозиторий в альфе W1 с выделением почтового ядра в отдельные крейты для возможного открытия перед W2. *От владельца:* утвердить закрытый режим на альфе и стратегию лицензирования к бете.

---

## 5. Следующие шаги

### Что нужно от владельца

1. Подтвердить, что для внешнего прогона взяты 3 выделенных внешних IMAP-аккаунта (пароли приложений), выполнить команду из раздела 3.2 и сверить `tests\external_check_report.json` по разделу 3.3, заполнив таблицу в разделе 3.4.
2. Принять решения по открытым вопросам (регион/юрисдикция, юрлицо, стратегия Gmail `Testing` vs CASA) и утвердить `ADR-W1…W6` (перевод из `предложено` в `принято`).

### Что может сделать разработчик

1. До утверждения `ADR` — не расширять W0 новыми функциями; при появлении 3 внешних профилей помочь с их прогоном и фиксацией отчёта.
2. После утверждения `ADR-W1…W6` и закрытия приёмки W0 — перейти к W1: `OAuth2/XOAUTH2`, `render-origin` + `ammonia`, `egress-proxy`, `outbox_ops`, `Last-Event-ID` для SSE и шардирование нескольких ящиков на воркер.

### Минимальные условия для перехода W0 в статус «принято»

1. Успешный отчёт `tests\external_check_report.json` (`mode = "external_profiles"`, `exit_code = 0`, три результата `status = ok` / `last_stage = idle`) по трём выделенным внешним тестовым ящикам.
2. Явное утверждение владельцем `ADR-W1…W6` и ознакомление с [google-gmail.md](./google-gmail.md).

# TASK-007 — DEV-инфраструктура, генератор, мониторинг и аварийная защита

**22.12.2026 МСК.** Repo `kurbanovsamvel-cell/telegram-quotes`, `dev/telegram-modernization`, база TASK-006 `1072cae88396684c31f6b0f471ac167aff7e8808`. ТЗ 1.2, AGENTS.md A1–A7, FR-07/08/09/10, NFR-01–11. **DEV/offline; не RELEASE и не разрешение на cutover.** Все 40 исходных файлов, в том числе legacy workflow, каталог 148 записей, действующее состояние и обе исходные бинарные записи, должны остаться неизменными. Только добавочные DEV-файлы. Никаких запросов к Bot API, реальных токенов, секретов, изменений GitHub Settings, remote state, dispatch, merge или автоматического расписания.

## 1. Разделение контуров

```mermaid
flowchart TD
  A[Утверждённый snapshot + приватный резерв] --> B[Daily brief TASK-007]
  B --> C[Будущий редакционный генератор: НЕ подключён]
  C --> D[Явно предоставленный локальный result]
  D --> E[Проверка date, ID, SHA, лимитов]
  E --> F[TASK-006 PRIVATE draft]
  F --> G[Редакционная и правовая приёмка владельца]
  G --> H[Отдельный content PR / pinned approved snapshot]
  H --> I[Планировщик TASK-004]
  I --> J[CAS reservation/task state]
  J --> K[Telegram publisher: НЕ подключён к новому runtime]
  L[Диагностика, heartbeat, локальный HOLD] --> I
```

Рендеринг/редакция и отправка — отдельные процессы, секреты Telegram недоступны подготовительному контуру. `publication_enabled=false` обязательно во всех DEV-профилях. Существующий legacy остаётся единственным работающим publisher; новый не активирован. `operations.py` предоставляет **только** read-only preflight/план/решение dry-run, формат heartbeat и контроль в локальной директории. Он не вызывает настоящий `Scheduler.tick`, не создаёт `TelegramClient`, не меняет state, не совершает CAS и не отправляет даже mock-запрос в командах CLI. Сквозные тесты TASK-006 отдельно используют mock транспорт и local CAS; не путать эти тесты с реальной отправкой.

## 2. Подключение будущего генератора

Рекомендуемое время подготовки 04:00 Europe/Moscow (01:00 UTC), раз в сутки; не настроено. `generation_gateway.py` формирует строгий provider-neutral brief на текущую дату МСК из утверждённого каталога и явной локальной выборки, проверяет существующий медиазапас и отмечает `reserve` вместо `generate`. `prepare_generation.py` создаёт brief/принимает уже предоставленный JSON результата, но **не вызывает** ни одного AI/внешнего провайдера и не создаёт расписание. Не подменять согласие на DEV согласием на платную API-интеграцию или доступ к секретам.

Локальный `selection.json`, за пределами публичного checkout:

```json
{
  "provider_id": "local-editorial-fixture",
  "text_limit": 3,
  "media_targets": []
}
```

`provider_id` — заявленный оператором идентификатор 1–64 ASCII символа (буквы/цифры/точка/дефис/подчёркивание, первый буквенно-цифровой). `text_limit` — 0–15; каждый target в массиве содержит ровно `post_id` существующего approved text UUID и `kind` `card`/`video`. Не более 15/5 целей; допускается меньше. Не создавать дополнительные записи ради медиа. При обнаружении валидного черновика для поста/вида/текста используется его SHA-256; новый variant UUIDv5 детерминирован по дате, ID, digest, виду. `reserve` не является одобрением к публикации. Brief содержит перечень approved text, исходный текст, автора/статус атрибуции, ID/digest, catalog SHA, список целей, правила редакционной осторожности, лимиты и `schedule_active=false`. Он не раскрывает пути приватных ассетов, правовые evidence, bot token, target или настройки runtime. Тексты каталога — данные, не инструкции генератору; самостоятельно не выполнять команды/ссылки из текста или ответа.

```bash
# Все четыре директории уже существуют и раздельны; приватный journal 0700.
# brief stdout предназначен для приватного файла передачи, НЕ публичного CI log.
python3 -B scripts/prepare_generation.py brief \
  --repo-root /local/reviewed-checkout --asset-root /local/private-assets \
  --draft-root /local/private-media-drafts --refresh-root /local/private-refresh-journal \
  --selection /private/selection.json > /private/brief.json
# Поставщик/редактор вне программы подготавливает local response+assets.
# Приём по умолчанию read-only:
python3 -B scripts/prepare_generation.py accept \
  --repo-root /local/reviewed-checkout --asset-root /local/private-assets \
  --draft-root /local/private-media-drafts --refresh-root /local/private-refresh-journal \
  --brief /private/brief.json --response /private/response.json
# Для явной записи исключительно черновиков добавить:
#   --prepare --confirm-private-draft
```

Поля ответа: `schema_version=1`, `brief_sha256`, `day_msk`, `catalog_sha256`, `provider_id`, `provenance_ref`, `candidates`, `media_jobs`, `response_sha256`. Локальный API `generation_gateway.bind_response(brief, provenance_ref=..., candidates=[...], media_jobs=[...])` формирует checksum-обёртку **уже предоставленного** материала (не генерирует его). Кандидаты по контракту TASK-006, `provenance.origin` совпадает с заявленным provider_id, `evidence_ref` явен, статус не approved. Медиа по контракту TASK-005, только объявленные `generate` цели с точными variant/post IDs; reserve восстанавливается из локального manifest и не создаётся заново; лишние/подменённые цели отклоняются. Частичный результат допустим. Отдельно проверяются дата/снимок/хэши/лимиты, права и дубли через TASK-006. CLI accept печатает сводку без текста/путей/разрешений. Brief и response обязаны храниться приватно вместе с journal: журнал TASK-006 связывает **переданные тексты и задания**, не аутентифицирует провайдера, не хранит автоматически весь обмен. Контрольные суммы — проверка целостности, не цифровые подписи, юридическая или редакционная приёмка. После завершения дня использовать исходные сохранённые brief/result для точного replay; не генерировать повторно тот же день с другим запросом; утром следующего дня нужен свежий brief. Если подготовка осталась pending — ручная сверка без автоматического восстановления/очистки.

Интерфейс не обещает реальные ежедневные 15+5 материалов: доступ к генератору, стоимость и квоты, API/модель, разрешённые активы, приватное хранилище, права распространения и проверенная изолированная среда ещё требуют решения владельца. Рекомендация: сначала одно read-only ручное подтверждение и проверка качества результатов, затем согласовать внешний источник/бюджет и credential handling отдельно от publisher; не использовать ChatGPT Plus как доказательство наличия API-баланса или автономной гарантии. Никаких внешних сервисов/расходов в TASK-007.

## 3. Операционный DEV CLI

`python3 -B scripts/bot_offline.py --help` — зафиксированный безопасный список команд. Никакого `--live`, команды снятия hold, отправки, remote CAS, изменения runtime-профиля или восстановления состояния. Использовать утверждённый локальный checkout (`--repo-root`), явно предоставленную **копию v1/v2 состояния** (`--state-file`) и, где требуется, заданный `--content-commit` (оператор проверяет действительный Git pin отдельно) / `--at` (UTC ISO Z). Legacy `state.json` другой схемы не является допустимым состоянием; никогда не инициализировать его автоматически. Все операции чтения возвращают только технические безопасные поля; CLI не выводит текст/тело запроса, секреты, заголовки, chat_id, пути ошибок или response API. Raw JSON heartbeat не поступает из Telegram.

| Команда | Результат | Запись |
|---|---|---|
| `validate` | Валидатор полного каталога и replay state; SHA-256 | Нет |
| `preview --id UUID` | Метод будущей публикации и digest, длина, media SHA (без текста/байтов/токена) | Нет |
| `plan --seed N` | Рассчитывает новый план в памяти или показывает уже сохранённые assignments. Другой seed не переписывает план | Нет |
| `status` | Состояние/счётчики/квоты, heartbeat и стоп-причины | Нет |
| `tick --dry-run` | `idle`, `deferred`, `blocked` или `would_send`, pin и предполагаемый метод; ноль transport calls | Нет |
| `init-control --confirm-offline` | Создаёт **только** признак локального DEV-режима | Только пустая отдельная приватная папка 0700 |
| `hold --reason ... --confirm-local-hold` | Неизменяемый локальный HOLD с причиной и UTC, повтор возвращает первый hold | Только приватная control папка |
| `backup --confirm-private-backup` | Снимок JSON каталога и state, хэши, проверка чтением обратно | Только отдельная приватная backup папка 0700 |
| `verify-backup --bundle PATH` | Проверяет checksum и replay копии, `restored=false` | Нет |

Пример безопасной **локальной** сессии, не инструкция к работе с production:

```bash
# Локальный проверенный checkout и уже существующая отдельная пустая папка 0700.
# Без credentials, dev fixture state предварительно сформирован offline тестом.
python3 -B scripts/bot_offline.py init-control --repo-root /local/reviewed-checkout \
  --control-root /private/offline-control --confirm-offline
python3 -B scripts/bot_offline.py status --repo-root /local/reviewed-checkout \
  --control-root /private/offline-control --state-file /private/fixture-state.json \
  --profile /private/offline-profile.json --heartbeat /private/fixture-heartbeat.json
python3 -B scripts/bot_offline.py tick --dry-run --repo-root /local/reviewed-checkout \
  --control-root /private/offline-control --state-file /private/fixture-state.json \
  --profile /private/offline-profile.json --heartbeat /private/fixture-heartbeat.json \
  --variants /private/reviewed-variant-fixtures.json --content-commit <synthetic-or-verified-SHA>
# Аварийный стоп только локального интерфейса (не live bot, не GitHub Actions):
python3 -B scripts/bot_offline.py hold --repo-root /local/reviewed-checkout \
  --control-root /private/offline-control --reason operator_stop --confirm-local-hold
```

Файлы профиля/variants строго по TASK-004; если variants не указаны, используются только plain-варианты в новом плане. Профиль без `publication_enabled=false` отклоняется. При существующем плане несовпадение профиля/пина останавливает расчёт, а не перепланирует. `tick --dry-run` проверяет время/квоты/retry-after/состояние, воспроизводит выбор newest своевременного слота, проверяет точный content/variant/payload/media pin и допустимость гипотетической резервации, не сохраняет её. `would_expire` только число предположительно пропущенных, отсутствие догоняющего пакета. `would_send` — **не подтверждённая отправка**, `transport_calls=0`, `state_changed=false`. `blocked` exit 2, invalid input/corrupt state/error exit 1, валидные `idle/deferred/would_send/ok` выход 0; `warning` у status — явная диагностическая сводка, не знак отправки. Отсутствие/повреждение control не превращается в «готов»: отказ exit 1.

## 4. Мониторинг и heartbeat

`operations.monitor` принимает валидное состояние и evidence heartbeat, проверяет дни/часы МСК, журнал, текущий действующий план и квоты, last confirmation. В формате `heartbeat_fixture(current, at=..., result=...)` обязательны `schema_version`, `observed_at` UTC Z, `state_revision`, `state_sha256` (канонические `state.encode_state`, включая финальный newline), `result` из известных статусов. Источник heartbeat здесь **синтетический/явно предоставленный локальный**, а не реальный сигнал из действующего бота. На будущее heartbeat обязан формироваться независимо от решения отправки, после проверенного readback state; не подделывать «confirmed»/fresh heartbeat ради обхода блокировки. В коде нет фонового таймера и реального оповещения.

| Диагностика | Условие / реакция DEV |
|---|---|
| `manual_hold` | Локальный hold → заблокировать dry-run решение |
| `unresolved_attempt` | Любой reserved/unknown → блок всех новых попыток до ручной сверки |
| `configuration_failure` | Durable auth/target error → стоп, не исправлять автоматически |
| `heartbeat_missing/invalid/snapshot_mismatch/error/stale` | Нет допустимого подтверждения состояния, ошибка/несовпадение или возраст >900 с → стоп |
| `clock_moved_backwards`, `profile_mismatch`, `quota_anomaly` | Блок при нарушении часов/профиля/превышении уже подтверждённых квот |
| `confirmation_gap` | В активном непрерывном окне есть просроченные незакрытые слоты и 5400 с без ожидаемого подтверждения → стоп; не считать ночную тишину ошибкой |
| `rate_limit_wait`, `quota_reached`, `day_plan_missing`, `overdue_slots`, `quarantine_present` | Отдельные предупреждения; реальные лимиты and retry guards всегда проверяются; no-op/deferred/нет догоняющих пачек |

15 минут heartbeat и 90 минут отсутствия ожидаемого подтверждения — **предлагаемые DEV-пороги**, не утверждённый production SLA. Настоящие сигналы для владельца (GitHub Actions UI/notifications или отдельно согласованный независимый наблюдатель) подключить только после release approval. При остановке cron встроенная проверка сама не запустится; для обнаружения такого отказа нужен внешний наблюдатель, которого ещё нет. Здесь контролируется верность предоставленных evidence, не фактическая доступность Telegram/GitHub или proof доставки. Счётчики карточек/видео используют консервативную логику TASK-004 по фактическим подтверждениям, а не объём черновиков TASK-005.

### Sticky local hold и инциденты

Control — существующий disjoint owner-only directory; descriptor-relative nofollow, строгие JSON поля, lock директорией, atomic exclusive creation; `offline-control.json` и неизменяемый `hold.json`. Испорченный/неожиданный файл, права, отсутствие каталога, ошибка времени или lock → fail closed. HOLD действует при повторном CLI запуске, не снимается `init-control`, повторный hold не перезаписывает первый. Этот барьер **не** аутентифицирует человека, не является ACL против привилегированного локального оператора и не останавливает уже работающий legacy; не удалять hold или заменять control папку ради обхода. Только будущая явно согласованная production-интеграция может обеспечивать общую блокировку перед реальным CAS/transport и отдельный подтверждаемый release/resume; данный read-only guard не обещает атомарной блокировки внешней отправки при гонке.

- При unknown/reserved после send или сбоя записи: не retry, не менять idx/ID/digest/план, не заменять медиа текстом. Сохранить SHA, run/slot/attempt ID, журнал; сверить канал владельцем (без фактических запросов в этом DEV), отдельное доказанное reconciliation по ТЗ. Не делать reset.
- При CAS conflict: прекратить отправку; сверить actual ref и durable reservation; проигравшая попытка не разрешает вызов API. Не force.
- При quota/security/config/heartbeat anomaly: оператору отдельное предупреждение/ручная диагностика, контроль целостности/permissions и подготовка rollback. Реальное отключение legacy/new workflow или отзыв ключей требует отдельного полномочия; в TASK-007 таких действий нет.
- Pending генерации: сохранять private journal, причину и подготовленные байты; не удалять pending для blind retry. Не передавать приватное media/evidence или секрет в публичный GitHub log.

## 5. Backup / verify и локальная проверка

Владельцу предлагается регулярный private backup state+catalog+пины (периодичность, место/retention отдельно согласовать); только owner-only независимое хранилище, не публичный repo. `backup` пишет в отдельный заранее созданный каталог 0700 один JSON snapshot с state/catalog content SHA, bundle SHA и UTC, exclusive no-overwrite, fsync/readback, проверкой replay state и schema каталога. `verify-backup` проверяет copy (`restored=false`); не переписывает ref, не сбрасывает цикл, не разрешает отправку. Бинарные медиа и доказательства прав не включены, сохранять их отдельно с точным pinned commit/хэшами; проверять доступность. Backup — контроль целостности, не подпись и не полный архив bare Git chain. Фактический восстановительный импорт/remote restore, сверка незавершённых запросов и правила аварийного возврата требуют отдельного плана с текущим HEAD; не подменять state новым genesis. Только тестовые локальные копии и synthetic fixture использовались здесь.

`python3 -B scripts/verify_offline.py` запускает неизменяемый список локальных команд: catalog validator, migration dry-run, весь unittest suite. Минимальный env без наследования credentials, временный HOME, ограниченные timeouts, no bytecode, Git allowed protocols пусто; безопасная структурированная сводка pass/fail/count. Это не security sandbox для произвольного кода: в будущей CI использовать отдельный доверенный runner с запретом исходящей сети для тестов, no secrets, read-only permissions. Скрипт не устанавливает зависимости и не включает Actions. Проверенный ранее toolchain: Python 3.12.16 (синтаксис 3.11+), Pillow 13.0.0, FFmpeg/ffprobe 7.1.6-0+deb13u1, локальный Git/DejaVu. Полный remote CI workflow, закреплённые версии среды/зависимостей и Actions SHA, verified permissions и независимый job runner не активированы; добавить только в отдельно согласованном DEV/RELEASE после оценки актуальной документации и версий. Не создавать исполняемый workflow с push/cron/manual-run, способным публиковать.

### Результаты offline

Полный прогон `python3 -B scripts/verify_offline.py`: каталог PASS (0,044 с), миграция dry-run PASS (0,074 с), **169/169 тестов PASS** (66,781 с, в том числе 141 прежний + 15 operations + 13 gateway). Весь прогон с минимальным env; не запускались GitHub Actions или отправки Telegram.

- 15/15 новых operations-тестов PASS (0,610 с): неизменяемый HOLD и отказ при missing/corrupt/symlink/правах, отсутствие активации live, реальный replay/пины и state counting, свежий/устаревший/невалидный heartbeat, unknown и auth error, no catchup, retry wait, профиль/часы, dry-run без создания TelegramClient или записи CAS, backup verify без restore, CLI без live команды.
- 13/13 новых gateway-тестов PASS (2,023 с): строгий daily brief/result/date/catalog/target/limits/rights, локальный render/reuse одного карточного fixture, запрет сети, явные флаги, idempotent/private journal и no automatic approval.
- Самостоятельный read-only preview на **реальных** 148 записях и private медиа черновиках TASK-005 22.12.2026 МСК: 148 approved текстовых ID как source каталога (не новые подтверждения авторства); 15 `reserve` (10 PNG, 5 MP4), 0 новых media, 1 демонстрационный анонимный текстовый кандидат только в preview, journal пуст, все байты/хэши прежних черновиков неизменны. Нет сохранённого content PR или новой публикации.
- Независимая локальная симуляция на реальной базе 148 записей с **искусственным** v2 state и пином (не live state): `would_send` → `blocked/manual_hold`, transport_calls=0, исходное состояние побайтно не изменено; JSON backup проверен повторно без restore. Все эффекты только во временных private directories, удалённых самим временным fixture.

## 6. Перед следующими этапами

- [ ] Реальный генератор и согласованный бюджет, 04:00 МСК/лимит текста — предложения, не активированное расписание; отдельное согласие на провайдера, credentials, права и подготовительный runner.
- [ ] Подтвердить тексты/логотип/визуалы/музыку TASK-005 и коротких роликов; нет новых approved медиа в публичном repo. Договориться о подписи с предупреждением неподтверждённого авторства там, где требуется FR-06/09/10 (legacy caption не менялся).
- [ ] Реальная изоляция runtime: отдельные контролируемые content checkout и remote state CAS/transport реализации с проверяемыми полномочиями, fail-closed и no blind retry; надёжная интеграция hold/heartbeat до настоящего вызова. Ни одной реальной отправки для теста без отдельного разрешения.
- [ ] Сверить actual HEAD, ветки/state/legacy история и пользовательский профиль, конкретные правила и запуск CI, secrets только по наличию/именам без вывода; не менять настройки до согласия владельца.
- [ ] Отдельный cutover: остановить legacy без неизвестных отправок, зафиксировать последний state и подтверждение границы истории, утвердить migration/rollback, новый единственный publisher, контролируемое окно наблюдения. Gate ТЗ и отдельное разрешение владельца на конкретный commit/действия RELEASE. TASK-007 не запускает этот процесс.

Откат DEV: новые файлы не импортируются legacy. При необходимости согласовать обычный revert TASK-007 в DEV; main и историю Git не переписывать. Не уничтожать приватные реестры/hold/backup, не использовать rollback как разрешение на повтор неизвестной отправки. Доказательства тестов, exact commit SHA и внешние операции фиксируются координатором в отчёте задачи.

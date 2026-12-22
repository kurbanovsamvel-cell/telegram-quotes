# TASK-011 — Приватное долговременное состояние и сохраняемый HOLD (DEV)

**22.12.2026 МСК · ТЗ 1.2 · DEV only / OFFLINE · DRAFT PR #1 остаётся HOLD.** Repo `kurbanovsamvel-cell/telegram-quotes`, ветка `dev/telegram-modernization`, исходный SHA `4132859d6b893a2c4156678cd67ceec20ed356e2`. Владелец разрешил разработку долговременного хранилища и аварийной блокировки **без подключения платных/реальных сервисов, изменения main и публикаций**. Не merge, не менять workflow, настройки, Secrets, Telegram, bot-state или другие репозитории. ADR ниже — реализация локального прототипа и предложение production архитектуры, не разрешение на выбор/оплату внешнего сервиса.

## 1. Исправление двух блокеров TASK-010

Старый `RemoteGitStateStore` сохраняет весь journal и projection в одном blob до 1 MiB. В одном образцовом дне из 42 simulated slot/receipt журнал-проекция занимала 197 243 bytes, грубая оценка ~5.3 эквивалентного дня; при потерянном readback уже подтверждённый result мог выглядеть как безопасный state, не имея независимого persistent HOLD.

Новые модули только добавлены, предыдущие локальные/GitHub адаптеры и legacy не заменены. `config/runtime.disabled.json` остаётся disabled; `publication_enabled=false` и `release_ready=false`. Ни один боевой entrypoint не создан.

| Компонент | Контракт |
|---|---|
| `sqlite_state_store.SQLiteStateStore` (stdlib SQLite) | Внешняя пустая 0700 fixture directory, explicit initialize confirm; одна каноническая immutable journal row на revision, SHA-256 chain, генезис со случайным store identity, CAS по старому head под отдельным local lock и transaction. Append-only triggers, precommit legal transition + replay + postcommit readback. Возвращает `Snapshot` старого интерфейса; 40-hex token — проверяемый prefix полного SHA-256 chain с collision rejection, не Git commit. В базе нет копии всей projection на каждую ревизию. |
| High-water anchor | Отдельный fsync anchor head/revision/bytes и стабильная identity. База и anchor обновляются последовательно (не атомарной двухфайловой транзакцией): любой несходящийся/непроверенный результат = fail closed. Same-instance in-memory high-water дополнительно блокирует rollback наблюдавшейся истории; полная совместная подмена/rollback обоих файлов после рестарта **не доказуем** локально. Нужен внешний monotonic witness и надёжное persistent hosting. |
| `durable_gate.DurableGate` | **Другая** приватная SQLite база с собственным append-only audit chain и внешним anchor. Привязка к стабильной identity state store. Начальное BOOTSTRAP HOLD, однократное явное arm *только fixture*, sticky operator HOLD. Перед любой резервацией — атомарная фиксация marker (run_id, slot_id, attempt_id, ожидаемые state revision/head/identity). Нет TTL, automatic clear, reset или override. |
| `guarded_fixture.GuardedFixturePublisher` | Только конкретные local stores, immutable planned assignment, внутренний synthetic transport, без инъекции сетевого клиента/credential. Read-only preflight по умолчанию, затем explicit confirm_fixture для одного mock вызова. Перед reserve проверяет marker и exact head; перед synthetic call перечитывает durable reservation, проверяет correspondence slot/attempt/pins/marker. Использует прежний PublisherService для reserve, классификации, финального CAS, quarantine. Старый scheduler планирует, wrapper принимает один explicit newest eligible slot; не новый production loop, не делает catch-up/expire. |

Права: owner-only 0700 dirs / 0600 files, symlinks/worktrees запрещены, никакие API keys и production IDs не используются; не помещать fixture dirs в репозиторий. SQLite rollback journal, synchronous FULL/EXTRA, проверка schema/size и файл anchor на надёжной локальной POSIX FS. Trust boundary — доверенный оператор; local lock/schema/hash guardrails не защищают от произвольного выполнения кода или root. Не считать две базы на одном диске независимостью от отказа диска и не копировать live SQLite через Git.

## 2. Протокол защищённой попытки

```text
approved immutable planned assignment
  -> read and verify state identity/revision/head & guard open
  -> gate.acquire(run, slot, attempt, expected head/revision)
     [durable outstanding marker, no expiry]
  -> compare_and_swap reserve (same marker, exact payload)
  -> verify actual durable reservation + marker again
  -> ONE built-in synthetic transport call
  -> CAS definitive confirm / explicit reject / unknown
     (+ required media quarantine if rejected media)
  -> verified readback exact result head, ancestry, run/slot/attempt
  -> separate gate.resolve only after definitive result fully verified
```

Safety property: если DB CAS результата реально успела записать confirm, но ответ/проверка потерялась, новая попытка запрещена независимым outstanding marker даже при `state.status==confirmed`. Не очищать marker в catch/finally. Если gate.acquire outcome uncertain, reserve/send запрещён. Если timeout, unknown, auth/target failure или любой CAS/mismatch возникает после marker, не переотправлять и не self-heal. Manual HOLD не теряет marker и не препятствует сохранению уже известного результата; release при HOLD запрещён. HOLD препятствует новой авторизации, но не может «отозвать» запрос, который уже начал выполняться снаружи; поэтому реальный in-flight нуждается в ручной сверке. Прототип не предоставляет live recovery: restart сохраняет HOLD/marker. В production recovery нужен отдельный осознанный owner-authorized workflow с audit доказательством и проверенной историей, а не переинициализация базы. Нельзя обещать exactly-once между внешним API и БД.

## 3. Ёмкость и проверяемые числа

В SQLite одна запись события хранится один раз; полная рабочая projection реконструируется только в памяти. Default лимиты **100 000 событий / 128 МиБ логического журнала**; один event <=256 КиБ. До admission ordinary event остаются минимум 3 event slots + 12 КиБ для подтверждения/unknown, reconciliation/quarantine; при исчерпании storage fail closed. Результаты полностью проверяются; свободное место физического диска и rollback-journal overhead не гарантированы logical quota. Физический page cap при defaults 963 248 128 bytes (защита от неконтролируемого роста file), gate имеет отдельный бюджет. Это предложенные локальные limits, не тариф, SLA или срок эксплуатации.

Выполнена отдельная воспроизводимая проверка `python3 -B scripts/check_durable_fixture.py`: 8 синтетических календарных дней, 576 synthetic planned slots (без подтверждений, без fake/real send). Реальный исходный каталог 148 записей только прочитан и проверен; тестовый каталог полностью отдельный.

| Показатель | Результат |
|---|---:|
| Canonical in-memory projection | 1 201 602 bytes |
| Старый Git blob cap | 1 048 576 bytes |
| Raw append-only event journal | 375 950 bytes |
| SQLite state DB file | 409 600 bytes |
| Проверка повторного открытия / identity / exact SHA / projection | PASS |
| Gate startup/restart HOLD | PASS |
| Mock/real transport / remote state writes | 0 / 0 |

Это **planning-only** sizing rehearsal выше старого cap, не 576 отправок и не доказательство пропускной способности многолетнего журнала. Полный replay + повторная проверка projection на каждой операции дороже с ростом истории. Реальное production хранение требует indexed slot/attempt/receipt projections с транзакционным pin/checkpoint и append-only audit archive, capacity alerts, резерв исхода, benchmark, retention/backup/restore, external monotonic witness. Нельзя обещать бесконечный журнал или считать 128 МиБ гарантом работы. Ограничения на новых платных провайдеров остаются.

## 4. Приёмка и аварийные процедуры (local DEV only)

```bash
python3 -B scripts/check_runtime.py
python3 -B scripts/verify_offline.py
python3 -B scripts/check_durable_fixture.py
```

Тесты новых модулей проверяют explicit initialization/arm, genesis/pins, конфликт двух CAS, one winner, durable restart, tampered/missing anchor и DB-only rollback, split-write uncertain, joint rollback на том же process witness, reserved capacity, 1 MiB+ projection, незаписанный/поддельный результат, чужой identity/attempt, сохранение marker при отказе после подтверждения, ручной HOLD, 429/unknown, карантин. В интеграции использованы лишь built-in fake receipts и test fixture state; сокеты/HTTPS constructor заблокированы. В случае ошибки не повторять action, сохранить DB/anchor files и журнал без секретов, не править/удалять записи, прекратить дальнейшие имитации. Проверять copy отдельно — **не стартовать копию как второй publisher**. В production recovery необходимо отдельное согласование точного, согласованно замороженного DB+gate+anchor backup (не копировать незакрытые файлы, учитывать rollback journal), restore rehearsal, новый reconciliation, внешний high-water proof и single-publisher fencing. Реальный backup/restore, deployment и monitoring ещё не реализованы; этот прототип намеренно не предлагает rearm после operator HOLD или unknown.

## 5. Production архитектура — отдельный выбор владельца

Использовать SQLite-файлы на стандартном GitHub-hosted runner в качестве production базы **нельзя**: новый job исполняется на заново предоставляемом окружении, его диск не является надёжным постоянным state. Actions artifacts/caches не transaction store и не независимый HOLD. Не переносить рабочие журналы/секреты в public repo. Хранение должно быть отдельно согласовано:

- **Рекомендовано для непрерывной автоматической работы с GitHub Actions:** приватное долговременное транзакционное хранилище (например, PostgreSQL на утверждённом сервисе). Права только необходимые row/event operations, atomic unique slot/attempt IDs и revision CAS, append-only audit, durable outstanding guard с отдельной фазой/доступом, проверяемый внешний witness, резерв для записи результатов, backups/retention. Ни один поставщик, аккаунт, тариф, доступ или бюджет пока не выбран и не подключён; нужен отдельный выбор, проверка официальных условий и разрешение. Реализовать provider-specific adapter после этого.
- **Без нового внешнего сервиса:** SQLite допустима только на отдельно утверждённой постоянно доступной приватной машине/диске с надёжным fsync, backup/witness и изолированным runtime. Не на временном CI runner и не на сетевом файловом шаринге с неподтверждёнными locking/fsync. Не запускать одновременно GitHub publisher и local publisher; migration/cutover отдельные.

До production также остаются: numeric channel identity + verified rights в read-only probe после отдельного согласия, жёсткий end-to-end timeout, согласованный scheduler/repeat/content policy, approved media rights и provider/budget, CI, drain/reconcile legacy, операторский runbook. Дневные 15 карточек и 5 роликов — максимумы, исходный schedule не изменён. Pull Request #1 остаётся Draft, no merge.

Официальные источники для следующего проектного решения: [SQLite atomic commit](https://www.sqlite.org/atomiccommit.html), [GitHub-hosted runner lifecycle](https://docs.github.com/en/actions/how-tos/manage-runners/github-hosted-runners/use-github-hosted-runners), [SQLite backup API](https://www.sqlite.org/backup.html). Это объяснение архитектурных ограничений, не подтверждение production настройки.

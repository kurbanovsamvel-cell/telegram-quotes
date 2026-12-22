# TASK-010 — Итоговое предрелизное ревью (DRAFT / HOLD)

**22.12.2026 МСК · ТЗ 1.2 · REVIEW/DEV only.** Repo `kurbanovsamvel-cell/telegram-quotes`. Владелец разрешил TASK-010 и создание **чернового Pull Request**; не разрешил merge, изменение main, включение production, подключение платного сервиса, создание/изменение bot-state, Secrets, settings, отправку даже тестового сообщения либо отключение/перезапуск legacy. Не затрагивать другие репозитории. Проект не готов к live.

## 1. Доказательства текущего состояния

Read-only снимок GitHub на момент проверки (он не заменяет свежую проверку перед выпуском):

- Dev HEAD перед TASK-010: `30daa7ca5d6b7f4767925c3caa91b79425a60669`; main HEAD: `1eb1f9b122616e6489d76f05be734c9c45a25147`; merge base: `76cb3e12a2edfdcacfe6d2f3200a7041f1bfb61e`.
- Dev ahead 12 / behind 21; 58 добавочных файлов в compare, без удалений/изменений унаследованных путей. Изменения main от merge base — только `state.json`, SHA динамический; исходные `post_bot.py`, `quotes.csv`, README, `images/foto2.jpeg`, `images/video1.mp4`, `.github/workflows/post.yml` совпадают побайтно по Git blob OID. Не rebase, не переносить старый dev state в main, не сбрасывать idx. В момент cutover заново определить final state.
- Список веток показывает только main и dev, признак protected=false; список rulesets пуст, detailed branch protection endpoint недоступен интеграции (403). Это не доказательство отсутствия всех возможных правил/ограничений; реальную матрицу полномочий должен проверить владелец. bot-state отсутствует.
- `post.yml` активен, в проверенной выборке Actions runs был in_progress workflow_dispatch на main. Состояние очереди временное. Legacy self-relaunch выполняется даже в always-ветке: не отключать лишь cron и не считать отсутствие текущего job гарантией завершения. Прежде чем слияние может стать частью релиза, согласованно остановить все новые/queued/in-flight legacy попытки и вручную сверить неизвестные исходы.
- Открытых PR на момент проверки не было. Действующий `post.yml` содержит только schedule и workflow_dispatch; нет push / pull_request события. `docs/offline-ci.workflow.example.yml` вне исполняемой директории, содержит намеренные placeholders. Черновой PR допустим как объект ревью; не запускать workflow вручную и не изменять settings.

### Проверка локальной репетиции объединения

Изоляция: 63 доступных текстовых Git blobs dev совпали по SHA1 с remote tree; два legacy бинарных blob подтверждены по remote tree (локальный checkout текстовый, сами бинарники не скачивались). Копия dev + исключительно точные байты **актуального на момент снимка** main state.json (хэш совпал) — локальная репетиция ожидаемого union, не реальный merge, не migration runtime history. В исходных checkout/remote state не внесены изменения.

| Команда | Результат |
|---|---|
| `python3 -B scripts/check_runtime.py` | HOLD, release_ready=false; 148; publication_enabled=false; zero transport and remote state writes |
| `python3 -B scripts/verify_offline.py` | validator PASS, migration dry-run PASS, **228/228 unittest PASS** на local rehearsal (86.8 s для tests) |
| `python3 -B scripts/estimate_state_capacity.py` | PASS, in-memory sample, 0 вызовов транспорта и 0 записей состояния |
| Сверка Git OID, diff и legacy workflow | PASS на закреплённых снимках; без реального API Telegram, без GitHub CI/боевого smoke |

Агент выполнил независимое ревью; не выявил препятствия именно для **draft PR**, но выявил перечисленные ниже блокеры merge/live. Недостаточно доказательств: действительный runtime, permissions, фактическое состояние и права бота, доставка и реальный CI не проверены.

## 2. Блокеры реального выпуска и обязательная приёмка

| Приоритет | Найдено | Требуемое условие приёмки |
|---|---|---|
| P0 – активация | `release_gate.py`, `runtime_preview.py`, `schedule_rules.py` намеренно не допускают live; HTTPS адаптеры принимают fake factory; CI — только пример. | Отдельный review production assembly, restricted entrypoint на точном immutable approved code/catalog SHA, startup disabled/HOLD, без путей обхода резервирования; полноценное ревью dependency lock/CI. Реальный переход не включать из PR. |
| P0 – аварийная безопасность | `service.py` делает durable reserve → one API call → result CAS/readback, что правильно. Но потеря readback успешно записанного результата может оставить state confirmed, тогда только локальный HOLD не блокирует следующий процесс. | Durable gate/outstanding marker, отдельная от транзакции результата. Сначала безопасно установить marker до резервирования; при любом сбое/таймауте/непрочитанном ответе gate остаётся закрытым без автоматического TTL; снять marker только после подтверждённого результата или по явно подтверждённому reconciliation. Непрочитанный gate/конфликт/ненадёжная сеть = zero send. Проверить restart/конкуренцию/crash между каждым шагом, ручной HOLD независимо от job. |
| P0 – сохранность истории | `remote_state.py` проверяет head и parent, но не полный invariant против rollback/force-reset; 1 MiB cap; state сериализует полный журнал + проекции. | Закрепить genesis, непрерывные revision/history и защищённое append-only хранилище; запрет изменения старой истории/удаления. Рост state, запас на final outcome, capacity alarm и archive/restore проверены; при недоступности — fail closed. Нельзя просто поднять cap либо удалить старые события. Требуется отдельный ADR хозяина о месте/стоимости хранения. |
| P0 – один отправитель | `.github/workflows/post.yml` сейчас active, self-dispatch в always; legacy исключение может не однозначно сообщить о доставке, idx — не полная история. | Остановка и дренирование legacy с отключением новых запусков, сверка последнего подтверждённого сообщения и unresolved; финальный main/quotes/state SHA после остановки, подтверждённая история или осознанный старт цикла. Никогда не два publishers одновременно, без слепого повторения. |
| P0 – цель / права | `telegram_client.py` умеет username и после отправки сверяет chat ID. Такая сверка не предотвращает отправку в неверно настроенный канал. | До activation в отдельно одобренной read-only процедуре сопоставить ID бота и неизменяемый числовой target channel ID, подтвердить необходимые права, запрет произвольного target/runtime input. Без отправки `getMe`, `getChat`, `getChatMember` для самого бота после разрешения владельца; результат проверяет владелец. Не запрашивать секреты в чате, не публиковать raw responses. |
| P0 – таймаут | `https_adapters.py` проверяет soft deadline между операциями, но не гарантирует жёсткий общий DNS/TLS/HTTP deadline. Граница часа/суток 120 s. | Внешний hard deadline, проверенный полный бюджет до начала запроса с учётом CAS/чтения/HTTP; любой kill после потенциальной отправки трактовать как unknown (marker остаётся закрытым). Тесты границ даты/часа, loss и retry_after, реальные API только после допуска. |
| P1 – контент и расписание | Тестовый профиль 1–3/час, 24h, max 72/day, pause, 15 кандидатов; реальные 10 PNG и 5 MP4 TASK-005 не утверждены к public repo/рассылке. | Утвердить частоту/ночь/повторы, реальный контент и музыкальные/визуальные права, approved reserve для будущих слотов. Generator provider, API budget, privacy/retention и editor gate — отдельно. Без этого 15/5 остаётся верхним пределом, не обещанием ежедневного объема. |
| P1 – инфраструктура и мониторинг | Offline runner проверен локально, heartbeat synthetic, CI YAML неактивно; credentials/scopes/runner isolation не подтверждены. | Проверить pinned image/actions/dependencies, isolated CI с read-only permissions, никаких секретов, без production events; pinned deployment, read-only проверка credentials scopes без чтения values, настоящий heartbeat/watchdog/alerts. После релиза наблюдение минимум 24h. |

## 3. Измеренный рост журнала и устойчивость контента

`scripts/estimate_state_capacity.py`: чистые in-memory переходы state на закреплённом каталоге и выключенном профиле, fixture 22.12.2026 МСК 00:00, seed 7, только текст, успешный исход у каждой потенциальной отправки; нет TelegramClient, CAS в Git или записи state.

| Показатель | Значение |
|---|---:|
| Synthetic slots / confirms | 42 |
| State bytes сразу после плана | 88 339 |
| State bytes после 42 synthetic подтверждений | 197 243 |
| Revision | 86 |
| Лимит remote state | 1 048 576 |
| Доля лимита после образцового дня | 18.81% |
| Грубая линейная эквивалентная оценка дней до cap | 5.32 |
| Эквивалент дней до исчерпания исходных 148 текстов при pause | 3.52 |

Это **не точный срок**: размер зависит от количества слотов, ретраев, медиа, длины истории и approved policy. Исходные 148 при таком темпе и запрете повторов не обеспечат постоянную работу. До 15 новых кандидатов в день (и ещё меньше утверждённых) не восполняют 42 использованных ID. Отдельно лимиты draft inventory 2000 и refresh journal 366 days требуют утверждённого долговременного архива. Ни одно значение не является новым утверждённым расписанием.

### Предложение ADR (нужен выбор владельца)

**Рекомендация:** оставить public GitHub для кода, PR и утверждённого каталога. Вынести рабочие state, receipts, outstanding marker, историю и контроль в отдельное приватное долговременное транзакционное хранилище с минимальными правами: уникальные slot_id/attempt_id и no-repeat по согласованному cycle_id, atomic revision/CAS, append-only outcome journal, отдельная транзакция gate, контроль размера/резерва для исхода и регулярный проверенный backup. Сервис, тариф/провайдер и регион — отдельно согласовать; нового аккаунта или подключения не создавать. Вариант отдельного приватного Git с chunked append-only history и компактным pinned checkpoint требует иного CAS протокола и защиты от rollback; простая ветка с цельным 1 MiB JSON — не постоянное решение. Не обещать exactly-once между Telegram и storage; приоритет HOLD над неоднозначным повтором.

**Редакционная политика:** рекомендую сохранять согласованное владельцем расписание при переключении; не придумывать вместо него новое. До cutover решить, как поддерживать утверждённый запас: больше подтверждённых материалов, отдельное разрешение на новый цикл с ограничением повторов или снижение дневного объёма. До 15/5 — максимумы в существующих слотах. AI черновики не могут автоматически удалять или изменять оригиналы или выдавать права на музыку; без approved reserve публикуются допустимые утверждённые тексты или безопасный noop.

## 4. Подготовка реальных сервисов — план без доступа к секретам и без API calls

1. **GitHub.** Владелец отдельно утверждает настройку protected main / rulesets, deployment identity и branch constraints (PR CI read-only, не использовать pull_request_target с секретами); environment production принадлежит только approved main workflow, секреты вводятся владельцем непосредственно в защищённый интерфейс (не в чат и не в code). Отдельно проверить, чтобы approval на выпуск не превращал каждую штатную автоматическую задачу в запрос человеку; per-job protection rules согласовывать. Token contents:write сам по себе не является гарантией записи строго в одну ветку. До выбора storage не создавать bot-state, PAT или GitHub App. Отдельно утверждается фактическая матрица доступов и read-only probe.
2. **Telegram.** Сохранить существующий канал и бота; менять identity/права/секрет только отдельным решением владельца. Проверить в защищённом окружении и только по отдельному permission неотправляющие методы getMe/getChat/getChatMember; проверка ID/минимальных прав, не реального message send. Публичный output — только pass/fail, без ID, token, полного URL, сырого ответа/лога; никаких test-сообщений. Не использовать нынешний секрет в DEV.
3. **Генератор.** Выбор provider-neutral pipeline с ограничением тем, качества, квот и редакционной приёмкой. Ежедневный brief может готовиться в приватном контуре; фактическое расписание подготовки в 04:00 МСК (01:00 UTC) — предложение. Если external API выбран, согласовать отдельный бюджет/лимиты, права/хранение и отдельный секрет; поставщик не получает token Telegram или write state. В TASK-010 никто не вызвал provider API.
4. **CI и cutover.** Draft PR не merge. Перед merge/production: proof закрытия P0/P1, точная ревизия PR, изолированное CI свидетельство, fresh legacy HEAD, согласованные остановка/dry-run migration/HOLD, подтвержденные права и готовность storage; затем только отдельное разрешение на конкретные изменяющие операции по `release-readiness.md`. Вести rollback checklist, не сбрасывая idx/confirmed state. После переключения подтверждать 1 publisher и мониторинг 24h. Без доказательств остаётся HOLD.

Официальные контракты для дальнейшей сверки (не доказательство настройки в этом repo):
- [GitHub environments и protection rules](https://docs.github.com/en/actions/concepts/workflows-and-actions/deployment-environments)
- [Управление deployment environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
- [Отключение и включение workflow](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)
- [Telegram Bot API, getMe/getChat/getChatMember](https://core.telegram.org/bots/api)
- [GitHub atomic createCommitOnBranch](https://docs.github.com/en/graphql/reference/mutations#createcommitonbranch)

## 5. Статус для review

**DRAFT / DO NOT MERGE / HOLD.** Отдельное разрешение на draft PR не является разрешением на merge/production. Ничего не включено. После выбора владельцем архитектуры долговременного state предложить небольшой обязательный этап remediation критических блокеров и затем повторную приемку exact SHA вместо бесконечного добавления DEV-обвязки.

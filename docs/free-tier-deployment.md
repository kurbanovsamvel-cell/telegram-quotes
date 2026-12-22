# TASK-013A — подготовка бесплатной инфраструктуры (исторический DEV / HOLD)

**Пересмотр 22.12.2026:** владелец предложил отказаться от облачного сервиса. Neon не подключён; этот проектный вариант пока отложен. Текущее предложение см. [GitHub-only / TASK-013B](github-only-deployment.md).

22.12.2026 МСК · Repo `kurbanovsamvel-cell/telegram-quotes` · base dev `760e7b0e4536427a38b45756ff5ad797e4e08ce2` · цель: $0 обязательных расходов. Владелец одобрил TASK-013 с требованием бесплатности. На этом этапе не создаём аккаунты, не добавляем карту, не выбираем платный тариф, не создаём облачные ресурсы или Secrets, не меняем workflow/main, не отправляем. Не считать согласие на TASK-013 подтверждением последней публикации, отдельных разрешений RELEASE или прав на распространение медиа.

## 1. Выбор кандидата и условия, проверенные 22.12.2026

| Компонент | Предлагаемый бесплатный вариант | Ограничение / gate |
|---|---|---|
| Код и runtime | Тот же публичный GitHub repo, стандартный Linux runner | Public стандартные runners бесплатны; без larger runners, Git LFS, платного Copilot, платных GitHub Packages/Actions artifact storage; не хранить state или ежедневные медиа в Git |
| State и история | Один проект Neon Free PostgreSQL, приватный, отдельная выделенная роль publisher | 1 GB Postgres/project, 100 CU-hours/month; организация Free без карты; Free не имеет uptime SLA |
| Контент и файлы | Neon Object Storage в том же проекте, private bucket | 5 GB storage/project; 5 GB/month egress **общие** с БД и остальными сервисами |
| Генерация | Существующая подготовка приватных черновиков ChatGPT + локальный рендер | Без стороннего платного API; подписка/лимиты ChatGPT отдельно от GitHub, автоматизация не гарантирует доставку, редакционную проверку или качество |
| Восстановление | Независимая приватная копия, например локальная у владельца, сверяемые digest/журнал | В Neon Free окно point-in-time restore 6 ч, не эквивалент 7 суткам резервов; постоянный независимый witness и восстановление ещё не реализованы |

Не использовать Cloudflare R2 с checkout/помесячным биллингом, AWS, платные storage/API или trial с автопереходом. Neon — кандидат, не подключённый сервис. Официальная страница Free указывает отсутствие необходимости в карте, блокирование compute при исчерпании compute/egress и отказ роста диска при превышении квоты. Смена тарифов возможна; перед provisioning и каждого release повторить сверку. Обнаружив несовпадение или неясный способ исключить расходы — **HOLD**, не заводить платёжный инструмент, не разблокировать оплатой и не маскировать остановку. Бесплатность важнее непрерывности отправок.

Источники:
- [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions), [standard runner specification](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
- [Neon plans and quotas](https://neon.com/docs/introduction/plans), [pricing / Free limits](https://neon.com/pricing).
- [Neon Object Storage](https://neon.com/docs/storage/overview), [credential scope limitation](https://neon.com/docs/storage/uploads/uppy-browser-signing).
- [Cloudflare R2 subscription](https://developers.cloudflare.com/r2/get-started/).
- [Neon consumption API availability](https://neon.com/platforms): detailed v2 billing-consumption history is listed for Launch, Scale, Agent, Enterprise, not Free.

## 2. Схема data plane (предложение для TASK-013B, не создано)

```text
Private reviewed draft -> local complete validation (TASK-012A)
    -> bounded private object uploads + SHA256/size readback
    -> approved manifest + dedup index -> PostgreSQL CAS transaction
    -> single active pointer, old snapshots still pinned
    -> GitHub short tick (standard runner, only approved code)
         -> read state & immutable manifest+catalog+variants
         -> optionally ONE selected object by pinned digest
         -> reserve durable slot + outstanding guard + quota
         -> one transport request only with separate RELEASE gate
         -> record result, release guard only on verified outcome
```

- DB rows (design): singleton generation/head with monotonic revision; unique stable post/variant IDs, normalized text and media digest; immutable snapshot manifest+status+day; exact active pointer; durable slot/attempt with unique keys; append-only event table; independent marker/lease for unknown outcome; pin table; reserved quota ledger; audit chain/checkpoint and recovery references. Data and slots must remain consistent under one transaction per state transition; CAS losing process may not send. **No SQL migration, Postgres driver or S3 client is implemented in TASK-013A**: cannot test real Postgres/object store here. Do not copy entire growing state journal into one database row per tick. No secrets/real Telegram target in Git.
- Runtime content key: `sha256/<64hex>` in an isolated private branch/bucket; manifest digest pins the immutable metadata file; other bytes verified against manifest SHA256 + exact length. S3 key contains no incoming path or text, no public URLs, no trust in ETag. Invoke the complete existing stage validation and editorial review before committing the active pointer. Use streamed length bounds and digest verification on actual provider client, not unbounded response reads. A valid digest proves bytes only, not rights, current active state or eligibility.
- `private_object_plan.py` implements this **offline** layout/read-set contract: canonical pinned manifest, exact 100/15/5 index/files, size caps, media type/id/hash, metadata reads plus at most one chosen PNG/MP4; text tick never downloads media. Full bundle readback during preparation; no full snapshot or archive on each tick. No network, upload, read, approval or deletion by the module.
- Neon credential with storage write is branch-wide and permits overwrite/delete; do not pretend S3 IAM provides prefix-specific protection. Isolate this project/branch from anything else. Publisher receives storage **read-only**, no bucket admin/write, distinct short-lived preparation credentials via a separately approved secret workflow; GC separate. No runtime credential capable of modifying the reviewed object. Immutable name alone is not write-protection: readback + hash, transaction-bound manifest and independent backups/witness mandatory. Validate actual permissions with nonproduction provider after provisioning.
- Old files leave active representation when the pointer changes, not physical DELETE at midnight. Keep at least 7 full prior days + active + staged plus all live/unknown/recovery pins; use authoritative reference resolution before any GC. No cleanup implemented/authorized; if full or uncertainty, stop preparing new bundles. Do not overwrite or reset existing state. Snapshots held by reservations never silently rebind.
- Independent high-water witness outside primary DB and backup/restore drills remain required (TASK-011); second Neon branch or copy inside the same project alone is not independent protection against rollback or provider outage. A free off-project hash-only witness would need separately approved storage, permissions, proof of rollback resistance, no public journal leakage. If this cannot be realized at $0, defer production, do not weaken invariant.

## 3. Capacity budget, limits and wake-up trap

Units decimal MB/GB; CU-hours = CU × active hours. Sample corrected archive raw contents (including report/preview) = 17,253,673 bytes; use this as approximate sample, not a bound for future generations. Proposal caps **whole staged manifest + files at 32 MB**, metadata up to 250,000 bytes for a read set, enough for this prototype but validate each final set; compress generated files without degrading rights/text/quality or mark incomplete. Soft threshold: 80% of each provider allowance. Included receipt reserve: 10 MB DB, 10 MB egress and 1 CU-hour; once a request has been attempted, saving outcome/locking on uncertainty takes priority over new admission.

Conservative 31-day example:
- 15-minute proposed query opportunity, 96 per day, 2,976/month. Assumption fixed 0.25 CU (verify actual configuration), no more than 60 s DB activity + 5 min idle tail each. 74.4 CU-hours for ticks + 3 CU-hours for other activity = 77.4 CU-hours; + 1 reserve = 78.4 of 80 guard. At every 5 min (288 daily), continuous awake at 0.25 CU alone could use 186 CU-hours in 31 days; the conservative disjoint-tail estimate is 226.2 incl. overhead. 0.5 CU also fails. No change to schedule or policy authorized here; proposed 15-minute **query** cadence must be reconciled with existing approved schedule and missed-slot policy, actual start delays and durable plan; skip missed slots rather than catch up. If not enough headroom, reduce DB activity only with owner-approved schedule constraints or HOLD. Must measure wake/scale/query/read volumes on actual provider, no guaranteed uninterrupted free runtime.
- 9 complete bundles (7 reserve + active + stage) × 32 MB = 288 MB + older pinned bytes and backups; project estimate assumes no additional older pins. All older pins, failed/staged objects/other branches must count toward actual 4 GB soft threshold. Without GC the store grows; don't delete for budget automatically.
- Shared egress: 3 bundle-equivalents/day (stage readback, at most selected media once across daily plan, one off-project backup) × 32 MB × 31 = 2.976 GB; 2,976 × 0.25 MB metadata = 744 MB; 250 MB other = 3.970 GB + 10 MB receipt reserve = 3.980 GB of 4 GB soft. At pilot size approximate 2.599 GB before reserve. No whole bundle per tick: even 17 MB × 72 × 31 is about 38 GB, exceeds Free. Read only the reserved media; retries, revalidation, repeated downloads must be accounted for. A full restore is separately budgeted.
- Assumed current/planned 500 MB DB incl. indexes/history, not measured provider usage; before 800 MB minus reserve stop additions, measure index/event growth, design eventual checkpoint/archival and verify full history for dedup. Do not delete accepted ID/text/media history. Account-wide 20 GB DB limit also matters (cannot inspect unrelated projects; require owner-confirmed safe capacity and trustworthy project/account usage evidence without touching other projects).
- At these assumptions 15-minute envelope fits; 5-minute probe, autoscaling beyond 0.25 CU, extra pins, long operations, missing telemetry or concurrent work may not. Actual cost cannot be proven from a static estimate. Free plan hard limit/provider behavior is separate from application soft guard.

`free_tier.py` contains pure bounded integer-vector budget/fixture admission rules: fail closed on missing/stale (>15 min)/future/other billing-period usage, unknown identity, wrong plan, payment method present, unverified zero-billing constraints, incomplete counters, unresolved attempt, plus pending reservations or receipt reserve that exceed threshold. Plans passing produce **fixture_capacity_ok**, never a live permission. Source of trusted project+account usage and billing evidence (including actual period, compute, shared egress, storage, concurrent reserved/unrecorded use) not integrated; availability/granularity on Free must be verified, no fabricated usage; if inaccessible, HOLD. Reserve incremental work atomically with state CAS; guard alone cannot enforce the limit or prevent a provider from changing terms. No provider API requests in fixture. Workflow doesn't call either module yet.

**Отдельный блокер Free telemetry:** в официальной таблице Neon v2 consumption history APIs перечислены Launch/Scale/Agent/Enterprise, Free отсутствует. Не использовать этот API как обязательный бесплатный механизм и не повышать тариф ради него. В следующем этапе проверить бесплатные project usage/console и доказуемую консервативную локальную квоту с ограничением всех доступов и pending; если полного независимого подтверждения не получить, live остаётся HOLD.

## 4. Cutover checklist (all actual steps still HOLD)

1. Owner confirms last channel message (legacy logs indicate row 27, «Любовь – единственный ответ на человеческое одиночество», next idx 28). This statement remains unconfirmed by channel owner. Keep legacy disabled. At pre-flight main `c3e10c3109880c7a9aa9e10606e27c9e621feaaa`, no active Actions runs, PR #1 draft.
2. Owner creates/signs into dedicated **Free** Neon org/project without entering payment details; recheck current free plan/limits, availability of actual usage evidence and storage. No trial upgrades, no other project touched. Provisioning only after separately confirmed scope; secrets entered directly through approved secret UI, never chat or repo.
3. Implement/review Postgres CAS, DB schema/migrations/unique constraints/append-only journal, independent persistent HOLD/witness, private object adapter, quota ledger, least privilege and backup/restore, with exact locked dependencies. Test nonproduction isolated resources free only, then full offline and read-only dry-run with explicit permissions. No real Telegram transport in tests.
4. Review last legacy state and approved stable content, rights, brand logo and short dash, migration/checkpoint; preserve original 148 seed and unknown history. Confirm schedule, daily plan and repeat policy, selected 15/5 quota, no more sends than current profile. No automatic release on success. Explicit owner approval of concrete PR SHA, release window, rollback and separately live activation.
5. On quota limit, billing uncertainty, failed provider, stale metrics, unknown send or ambiguous pin: no new publication; preserve DB/manifest/old backup, reconcile outstanding durable attempt (do not automatically resend); no paid fallback, no resetting or cleanup without proof. Notify owner. Restore only from independently reviewed state under single publisher gate. 

## 5. Acceptance

```bash
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_free_tier.py -q
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_private_object_plan.py -q
python3 -B scripts/check_free_tier.py
python3 -B scripts/check_daily_rotation.py
python3 -B scripts/verify_offline.py
```

Tests T36–T40: capacity arithmetic/negative cases; 80% + reserve/pending bound; verified plan and current/fresh usage fixture gate; pinned manifest/card/video/only-selected access, tamper and bounds; all earlier regressions and full local 100/15/5 real codec rehearsal. None demonstrates live Neon/actual billing enforcement; next phase is provider implementation and separate setup, not enabling publication. Фактические результаты:

- Focused tests: free tier 18/18, object plan 8/8; `scripts/check_free_tier.py` PASS: предложенный 31-дневный envelope с резервом проходит; опрос 5 min и 0.5 CU не проходят.
- `scripts/verify_offline.py`: catalog PASS, migration dry-run PASS, **323/323 offline-теста** (297 ранее, 26 новых); 104.226 с на unit tests; publication_enabled=false.
- `scripts/check_daily_rotation.py`: PASS, 100 synthetic rows, 15 реальных технических PNG, 5 реальных MP4 5–7 секунд, local pinned readback и 21 read plan (20 media + plain). Staging 736 854 bytes, plain read 57 981 bytes, 668 273 bytes synthetic media. Не измерение production-расходов, не новые медиа канала; 148 seed unchanged, zero live sends/provider writes.
- Отчёт не меняет legacy files, workflow/config flags, active content/Secrets; actual PostgreSQL/S3/usage service не подключён и не протестирован. Rollback на стадии DEV: отдельный revert TASK-013A commit только в dev после согласования; нет production состояния или процессов, требующих отката. Барьер перед следующим этапом: проверить Free telemetry/permissions, реализовать provider adapter и независимый witness, сверить последний пост с владельцем.

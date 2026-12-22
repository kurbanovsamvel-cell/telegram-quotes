# TASK-009 — Единая DEV-сборка и безопасная конфигурация выпуска

**22.12.2026 МСК · ТЗ 1.2 · DEV only.** Repo `kurbanovsamvel-cell/telegram-quotes`, ветка `dev/telegram-modernization`, исходный SHA `24b057ea547153dc9ac0fbe1438a7d842bde928f`. Не RELEASE. Все 53 исходных blob (включая legacy workflow, state, оригинальные цитаты и два бинарных файла) сохранены побайтно. Изменения только добавочные. Никаких секретов, создания bot-state, включения внешнего AI, отправок даже тестового сообщения, dispatch, merge и записи main.

## 1. Разделение контуров и состояние

- `config/runtime.disabled.json`: единственный новый предложенный **неисполняемый** production-дескриптор; mode disabled / publication_enabled false, отдельно выключены live transport, remote state и daily refresh; provider null. Флаги approvals обязаны оставаться false. `schedule_profile` — прежние DEV defaults A4 (1–3/час, 24 часа, до 72/сутки, min interval 720 s, planned gap 900 s, lateness 1200 s, CTA 10%, pause); **это не согласованный рабочий профиль**, не менять текущую частоту. Медиа: не более 15 карточек и 5 MP4 5–7 секунд за сутки МСК, не добавочные сообщения.
- `release_gate.py` / `scripts/check_runtime.py`: строгая проверка exact repo/ref, disabled keys, квот и canonical SHA-256 исходных 148 approved текстов, source commit label и числа записей. Новый профиль/секрет/неизвестное поле/подмена SHA/попытка true отклоняются. Отчет всегда HOLD и release_ready=false; никто не может сам себе выдать разрешение изменением JSON. Здесь не проверяется реальный remote HEAD/branch protection, а метка commit не подменяет проверенный Git checkout.
- `runtime_preview.RuntimePreview` / `scripts/runtime_fixture.py`: сборка TASK-002/003/004/007 в изолированном локальном fixture. Genesis + pin каталога/вариантов/профиля + durable local Git CAS + control. Синтетический Telegram transport — встроенная заглушка, никакой factory/credentials не принимается. Метка commit декларируемая, байты и digest проверяются, исходный snapshot должен быть неизменяемым во время операции. План и tick по умолчанию read-only; для записи только явно подтвержденный local fixture, не state рабочего бота. Синтетический heartbeat не доказывает uptime. Scope local directory и advisory locks — guardrail, не sandbox против произвольного доверенного локального кода.
- `daily_refresh_preview.py` / `scripts/preview_daily_refresh.py`: стабильная псевдослучайная выборка по дате МСК, SHA каталога, seed и типу, до 15 текстовых кандидатов / 15 карточек / 5 видео, отдельные виды и уникальные post_id в одной выборке. Существующий черновой reserve с совпадающим post digest допустим вместо нового рендера; остаток daily/общего бюджета учитывается. TASK-007 gateway повторно проверяет инвентарь, текст, хэши, квоты и приватный журнал. Подготовка только из фактически предоставленного offline результата; повторная передача того же результата за дату не перерендеривает, иной запрос за уже подготовленную дату блокируется. Оригинальные 148 записей неизменны. Нет платного или бесплатного AI call, cron, автоматической приёмки либо изменения каталога.
- `https_adapters.py` / `remote_state.py` TASK-008: подготовленные протоколы остаются отдельно, не подключены к новой сборке. Режим runtime с любым реальным транспортом или веткой bot-state отсутствует. Реальные credentials, API behavior, ограничения времени network job, permissions, genesis/history и предел журнала (1 MiB) — отдельная RELEASE проверка.

Выборка медиа для приватных черновиков охватывает каталог, не обещает соответствие всем будущим слотам текущего дня. После утверждения запаса scheduler выбирает случайные допустимые варианты только внутри уже определённых постов/слотов; может быть менее 15/5. В реальной схеме желательно готовить запас **заранее для ближайшего перечня постов**, а не перезаписывать текущий дневной план. 04:00 МСК (01:00 UTC) — только предложенное окно подготовки, не включено.

## 2. Повторяемые безопасные проверки

Из checkout:

```bash
python3 -B scripts/check_runtime.py
python3 -B scripts/verify_offline.py
```

Первая команда выполняет только проверку descriptor и каталога, не подключает scheduler, клиент или state store. Вторая выполняет валидатор каталога, dry-run миграции и все unittest без credentials. В новых тестах сетевые конструкторы заблокированы; рендер тестовых картинок/MP4 локален. Legacy workflow в .github/workflows не менялся.

Пример **локальной симуляции** на отдельной пустой 0700 директории за пределами checkout и любого worktree (не путь к рабочему state):

```bash
FIXTURE=$(mktemp -d)
python3 -B scripts/runtime_fixture.py init --fixture-root "$FIXTURE" --at 2026-12-22T01:00:00Z --confirm-fixture-write
python3 -B scripts/runtime_fixture.py plan --fixture-root "$FIXTURE" --at 2026-12-22T01:00:00Z --seed 1
python3 -B scripts/runtime_fixture.py plan --fixture-root "$FIXTURE" --at 2026-12-22T01:00:00Z --seed 1 --confirm-fixture-write
```

`tick` со временем из плана по умолчанию dry-run. Только `--confirm-fixture-write` выполняет synthetic CAS, mock Telegram и outcome. `--scenario timeout` даёт synthetic unknown и sticky HOLD, `--scenario rate_limited` проверяет ограничение 429, `hold --reason operator_stop --confirm-fixture-write` ставит local HOLD. Не использовать сценарии как реальные отправки. CLI работает с text-only pinned catalog; тесты mixed media используют синтетические approved PNG/MP4 и отдельные fixture snapshots. Для настоящего owner media требуется review отдельно.

Пример новой read-only daily подготовки (только четыре заранее созданные отдельные директории; asset, draft, refresh вне checkout и private output 0700, без symlinks, refresh 0700):

```bash
python3 -B scripts/preview_daily_refresh.py \
  --asset-root "$ASSETS" --draft-root "$DRAFTS" --refresh-root "$REFRESH" \
  --at 2026-12-22T01:00:00Z --seed 12
```

Команда выводит лишь счётчики, digest и дату, не текст или пути исходников. При отдельном явном `--output-root "$HANDOFF" --confirm-private-write` сохраняет одно безопасное локальное `brief-YYYY-MM-DD.json` (0600, atomic exclusive file, без перезаписи). Использовать продолжение TASK-007 `prepare_generation.py accept` только после предоставления валидного локального response; для рендера необходимо отдельное подтверждение private draft, для переноса в approved — реальная редакционная, визуальная, правовая и звуковая приемка. Не хранить handoff в GitHub, не передавать приватные материалы и секреты в публичные логи.

## 3. Испытания и CI

Тесты проверяют полный цикл: формирование ежедневного brief, ответ-заглушка -> приватная подготовка и повторный запрос -> тестовые review evidence (НЕ реальное разрешение) -> утверждённые только в fixture медиа -> CAS plan -> read-only tick -> synthetic send -> CAS confirmation; ручной HOLD, timeout/unknown, rate limit, конфликты, SHA/профиль/медиа tamper. При достаточном инвентаре — simulated day 15 card + 5 video + 1 plain без дополнительных слотов; следующий день МСК с новым счетчиком, стабильные IDs и отсутствие повторов. Проверяются точные пределы выдачи, а не обязательный объём.

`docs/offline-ci.workflow.example.yml` — **неактивный** образец для отдельного review. Ни один новый файл не лежит в .github/workflows. Образец не исполним как есть: до утверждения CI нужно выбрать и проверить pinned sandbox image и exact checkout commit SHA, проверить Python 3.11, Git, Pillow, ffmpeg/ffprobe, шрифт, лицензии и dependency integrity; запустить только offline проверки с read-only Contents, без секретов, только PR event, без write, cron, dispatch и pull_request_target. Подтвердить минимальные права и фактическую изоляцию сети в выбранном окружении. Не считать локальный pass зелёным GitHub CI. Нельзя включать новый workflow в рамках TASK-009.

## 4. Оставшиеся решения до боевого перехода

1. Владелец отдельно подтверждает профиль публикаций (allowed hours/days, daily limit, интервал, CTA, повторный цикл), вариант хранения state и доступность надежной остановки. Не выбирать за него эти параметры. По текущему descriptor ни один release gate не закрыт автоматически.
2. Утвердить реальные медиа и права, резерв, способ подготовки новых текстов (локально/внешний provider), профиль отбора и отдельный лимит расходов при API. Заранее готовить inventory для будущих approved слотов; автоматический генератор не настроен.
3. Согласовать точный production assembly и isolated CI, реальные credentials строго через защищённые механизмы без передачи агенту, read-only проверку сервиса и отдельное разрешение на операцию записи state. Проверить branch rules / least privilege и growth cap.
4. Подготовить draft PR только с разрешения владельца; review exact SHA, совместимость и migration replay на копии. Не merge main и не менять legacy. Отдельное RELEASE-окно по §7 ТЗ и `release-readiness.md`: остановить и дренировать legacy, подтвердить финальную историю, durable migration, единственный новый publisher initially HOLD, отдельное live approval и наблюдение. Никаких импровизированных тестовых отправок.

TASK-009 завершает **DEV-сборку и испытания**, не означает готовность live подключения. Необходимые оставшиеся действия отличать от повторной разработки уже протестированной логики.

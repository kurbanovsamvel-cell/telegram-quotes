# TASK-012A — суточная смена полного рабочего комплекта (DEV)

22.12.2026 МСК · ТЗ/AGENTS.md 1.3, FR-11 · исходный dev SHA `4ddd895a2e6400e78b0c26cca858db8d424f92ad` · **Draft PR #1 / HOLD / OFFLINE**. Самвел разрешил обновление ТЗ и разработку в dev, не реальную генерацию, внешнюю БД, очистку legacy, изменение main или публикации. Выбор PostgreSQL отложен до проектного решения по долговременному state и content storage.

## Контракт

Готовый комплект содержит ровно 100 новых утверждённых базовых текстов и отдельно 20 медиа (15 PNG 1080×1080 и 5 MP4 5–7 секунд, с аудиодорожкой). Каждое медиа связано с отдельным базовым post_id; в CSV нет дополнительных строк для медиа. При полной смене старые файлы **исчезают из активного представления**, но предыдущие снимки доступны по pin. Они не удаляются с диска в этом прототипе. Ни одного изменения в legacy checkout, `quotes.csv`, `images/`, `content/posts.json` или `state.json`; ничего не удалено из Git history.

```text
private_rotation_root/     # 0700, вне checkout, отдельная от входа
  seed.json                # закреплённый baseline catalog digest и dedup seed
  active.json              # store_id, history; последний элемент = active snapshot
  anchor.json              # отдельный fsynced high-water digest
  snapshots/
    <manifest SHA256>/
      manifest.json
      quotes.csv           # UTF-8, headerless text;author
      content/posts.json   # канонический каталог из 100 текстов
      variants.json        # 20 TASK-004 media metadata
      images/              # только 15 новых PNG + 5 новых MP4
```

Первый initialize не активирует комплект: старый бот сохраняется отдельно. Прежде чем real migration, владелец сверяет историю, базовые 148 ID/text и реальные legacy media SHA256. Не считать известной всю прежнюю историю. Входные каталоги вне repo, owner-only dir 0700/file 0600; нельзя обходить root, symlink, hardlink, добавлять лишние файлы/пути. Семантика совместимого CSV ограничивает неоднозначные поля: не допускает разделитель «;», двойные кавычки, переводы строк или управляющие разделители внутри поля, а также начальные/конечные пробелы. Невалидный текст следует отправить на редакцию, а не исправлять молча. JSON и CSV формируются вместе. CSV только совместимая проекция базовых текстов: никогда не направлять legacy publisher на этот файл, он не восстанавливает привязки новых медиа.

## Fixture API (не вызывает Telegram или GitHub)

```python
from datetime import datetime, timezone
from telegram_bot.daily_rotation import DailyRotation

# existing empty owner-only directory; explicit reviewed seed input
store = DailyRotation.initialize(
    private_root, baseline_catalog=baseline, baseline_media_sha256=seed_media,
    confirm_fixture=True,
)
head = store.read()
mid = store.stage(
    approved_catalog, approved_variants, candidate_root,
    target_day="2026-12-23",
    at=datetime(2026, 12, 22, 1, tzinfo=timezone.utc),  # 04:00 MSK
    expected_head=head.head_sha256, confirm_fixture=True,
)
# separately supplied exact reviewed digest; simulated approval in offline tests
new = store.activate(
    mid, reviewed_digest=reviewed_digest,
    at=datetime(2026, 12, 22, 21, tzinfo=timezone.utc),  # midnight MSK
    expected_head=head.head_sha256, confirm_fixture=True,
)
# all files from one pinned immutable directory; never reread current pointer
# between loading catalog and media:
snapshot = store.read_pinned(new.manifest_id)
```

Stage только в предыдущие сутки МСК, activation только в целевой день, с точным ожидаемым head; отдельное согласие на digest точных bytes и даты. 04:00 / 00:00 — проектные точки будущего расписания, не установленный cron. Идемпотентный повтор той же версии в тот же день не переписывает состояние, другой комплект того же дня отклоняется. Stage не меняет указатель active; после проверки switch одним replace указателя и fsync, затем update отдельного anchor и readback. Ни одна запись активного снимка не перезаписывается. Каждая принятая версия проверяется по истории и полным SHA256 файлов. Прежняя история уникальных post/plain/variant ID, нормализованного текста и media SHA256 проверяется при смене; exact dedup **не** смысловая проверка, не полный архив прежних реальных публикаций.

Медиаслой применяет валидаторы TASK-001/004 и действующий технический декодер TASK-005 при stage и повторно при activate; обычное чтение проверяет полные хэши без повторного декодирования. Флаги approved/editorial/rights/logo/audio — входное объявление из доверенного редакционного процесса, а не автоматически доказанная лицензия, корректность текста или логотип. Отдельная human review по digest целевого комплекта обязательна. Sandbox fixture не получает реальные credentials и принимает только явные локальные данные. Код генератора/планировщика и действующий workflow не изменены.

## Отказы и сохранность

- При отказе до switch подтверждённый старый снимок остаётся доступен; если новый набор отсутствует, будущий live publisher может брать только прежние допустимые неиспользованные публикации при соблюдении расписания, квот и отсутствии HOLD, не начинать цикл заново.
- Если pointer и anchor разошлись, read/activate блокируются. Если оба успели fsync, но ответ потерян, согласованное новое значение может быть обнаружено при read; это НЕ гарантия независимого durable HOLD для неизвестного исхода ротации. Оператор должен сверить точный digest и журнал; реальная интеграция требует независимого gate, без автоматического восстановления/перезапуска.
- Права и hash chain для доверенных сотрудничающих процессов не защищают от владельца/root, способного подменить оба файла и снимки согласованно после рестарта. Same-process witness ловит rollback уже наблюдавшейся истории; для production нужен внешний monotonic witness и надёжный storage. Никакого exactly-once между внешним API и БД не обещается.
- Хранение предыдущих снимков минимум 7 дней — целевой регламент. В fixture реализовано **сохранение всех** staged/accepted снимков, без garbage collection: лимиты 366 принятых дней, 400 snapshot directories, 8 GiB логических файлов, metadata ≤40 MiB. При исчерпании бюджета — отказ. Это не гарантия свободного диска или многолетнего SLA. В production для безопасной очистки необходима доказанная карта retention/pins и проверенный backup/restore; при неизвестной ссылке нет удаления. Публичный Git хранит историю удалённых файлов, поэтому медиа без необходимости не накапливать в Git.
- Полная проверка каждого исторического снимка при чтении растёт с историей. Это безопасный локальный контракт не оптимизированный state/media backend для GitHub-hosted CI. Нужны постоянное приватное хранилище, индекс истории, транзакционная связь с планами и TASK-011 outstanding marker, сохранение pins и механика cutover. Смена даты/комплекта не разрешает новые отправки при HOLD и не заменяет зарезервированный payload.

## Offline проверки

```bash
python3 -B -m unittest discover -s tests -p test_daily_rotation.py
python3 -B scripts/verify_offline.py
python3 -B scripts/check_daily_rotation.py
```

Последняя команда — независимая техническая репетиция со 100 синтетическими текстами, 15 настоящими PNG, 5 настоящими техническими MP4 с синтетическим тоном, явно scoped fixture approvals; baseline 148 исходных текстов прочитан только для seed, baseline media hash в этой репетиции синтетический. Не использовать эти файлы как медиа канала; фактического согласия на визуал/музыку нет. Временная папка автоматически очищается как тестовый workspace, а не как очистка активной медиатеки.

См. FR-11, T29–T35, ADR-012; TASK-006 остаётся исторической реализацией подготовки черновиков с прежними лимитами 15 текстовых кандидатов. Disabled runtime не изменён и не запускает новую смену. Реальные ежедневные новые 100/15/5 ещё требуют согласованного источника, прав, редакционного процесса и budget/throughput проверки.

### Фактический результат приёмки

- `scripts/verify_offline.py`: validator PASS, migration dry-run PASS, **295/295 offline-тестов** (270 прежних + 25 новых; 103.121 секунды на тесты). Флаги publication/refresh неизменны, release HOLD.
- `scripts/check_durable_fixture.py`: PASS, 8 тестовых суток / 576 плановых слотов, SQLite переоткрыта, независимый gate HOLD, 0 вызовов транспорта. Не реальные отправки.
- `scripts/check_daily_rotation.py`: PASS, 100 CSV строк, 15 действительных PNG, 5 действительных H.264/AAC MP4 с 5–7 секунд и аудио, всего 668 273 bytes синтетического media (не оценка реальной иллюстрированной медиатеки), повторно проверены все хэши после switch и restart, baseline 148 неизменён, 0 реальных вызовов и remote writes во время испытания. В unit tests проверена полная смена двух разных календарных комплектов, доступность прежнего pin, точные дубли, stale CAS и lock, неутверждённое/неполное media, сбои до switch, split pointer+anchor и потеря ответа после полной записи, rollback witness, предел и отказ без удаления.
- Реальный scheduler/provider/witness/архивная очистка ещё не интегрированы; эта приёмка не даёт разрешения на production.

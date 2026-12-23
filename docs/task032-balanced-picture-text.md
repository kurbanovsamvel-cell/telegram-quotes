# TASK-032 – 30 pictures + 30 standalone texts; private videos only

**DEV / offline; separate RELEASE required.** Owner's instruction on 23 December 2026:
«Надо сделать так, чтобы в день было 30 картинок, 30 высказываний, и 5 видео присылать мне.»
Starting with the next newly approved future-day plan (from 24 December Moscow time), target
60 unique public publications: 30 captionless pictures, 30 standalone texts. Five 15-second
videos are private chat deliverables and are **never** exported to the public publication
bundle, uploaded to public GitHub, or assigned to the Telegram bot.

## Versioned approval and scheduling

- Preserve 100 UTF-8 CSV candidate rows, semicolon-separated with no header. There must be
  exactly 50 attributed quotations (`Текст;-Имя Автора`) and 50 original phrases (`Текст;`).
  The project editor checks exact quotations, authors and sources before separate owner approval;
  the runtime does not independently prove authorship or rights. No reusing historical
  normalized text/immutable IDs. Stable IDs remain derived from text alone, including
  across changes in author or media format.
- New immutable public approval `format: 3` retains `day`, `csv_sha256`, `variants_sha256`,
  `approved: true`, `text_only: false`. Variants contain **exactly 30** owner-approved
  distinct PNG bytes and associated distinct base post IDs; 15 associated with attributed
  quotes and 15 with original phrases, with no videos. The 30 separate standalone text posts
  are 15 attributed and 15 original drawn from the remaining non-card IDs. Every assigned post
  has a distinct ID. Author lines on standalone text are rendered exactly once as «– Автор».
  No caption or CTA is delivered under media.
- New immutable profile `msk-day-night-balanced-30-v2`: 2–4 scheduled publications in each
  full Moscow hour 08:00–22:59, 1–2 in 23:00–07:59, at least 12 minutes planned spacing.
  Randomly fill or trim within those bounds to reach exactly 60 slots when still feasible.
  Partial first hour (e.g. rollover at 00:07) is permitted if remaining hours can reach 60.
  If insufficient distinct approved posts, pictures, or available slots remain, HOLD instead
  of dropping the required ratio or publishing a duplicate. GitHub and Telegram delivery
  timing, expiry guards, rate limits, and unresolved sends can reduce **actual** deliveries;
  never catch up by overriding limits or sending a second attempt.
- The accepted `format:1`/2 bundles and `msk-day-night-v1`/older profiles remain
  replay-compatible with all previously committed dates, including 23 December 2026.
  No rewriting historical catalog/assignment hashes, plan, index, state or witness.
  New live rollover from 24 December requires format 3; previously pinned plans remain
  authoritative. Historical legacy videos, if already explicitly pinned, are not altered.
  New plans contain none. Old captioned media compatibility is not changed.

## Private preparation and public conversion

1. Produce the private dated draft (not approved or uploaded): 100 new CSV candidates as
   above; matching `content/posts.json` with plain author name (without separator dash,
   null for an original); thirty individually checked 1080×1080 PNGs with original logo,
   readable text and, as appropriate, attribution, plus card manifest; five private
   15-second videos with separately verified music rights if available. Preserve source
   ledger privately and compare history. Verify exact CSV/JSON quote and author match,
   no duplicate media/IDs, no unsupported paths; owner must approve facts, visual and rights.
2. After owner has explicitly approved the exact date, CSV and image bytes and the archive
   SHA256, run the **offline**, format-3 conversion in an isolated workspace:

```bash
PYTHONPATH=src python -B scripts/prepare_approved_media_pack.py \
  draft.zip quotes.csv public-out --day YYYY-MM-DD \
  --csv-sha256 <approved-csv-sha256> --archive-sha256 <approved-archive-sha256> \
  --owner-approved --balanced-cards
```

The converter checks archive and CSV hashes, matching texts/author names, PNG format and
1080×1080 dimensions, media file hashes, unique PNG bytes, and exact 30-card /15+15 attribution
distribution. It stages and atomically renames a fresh local output directory; no partial public
output on ordinary validation failure. The resulting directory contains **only** `quotes.csv`,
`variants.json`, `approval.json` and 30 PNGs under `images/`. Private videos from the source
archive are not read, extracted or referenced by the exported manifest. Source archive, clips,
music and provenance reports never go to public GitHub. Preserve the private archive.
3. No content update through this script. An explicitly authorized atomic protected
   `bot-content` update must use only this verified public output and its hashes. Read back
   the exact commit, manifests and files. If incomplete, do not approve.

## Separate release and rollback

Use the prior reviewed-release process (TASK-030): exact tested SHA, protected PR and
explicit merge permission, safe hourly cutover with no active unresolved send, inspect,
update only the existing exact release pin, one authorized owner session and check first
normal confirmed send plus successor (no extra forced post). Do not commission or migrate
state, modify Secrets/rulesets, change the retired workflows or dispatch any unauthorized
workflow. Before 00:00 Moscow the existing pinned current-day pack/plan keeps running.
Never silently substitute stale or incomplete new-day approval. Rollback is a separately
approved PR/exact pin while retaining all committed history; it must support the pinned
current-day profile. Once a format-3 day is planned, do not simply restore a pre-format-3
binary that cannot replay it; HOLD and fix forward if needed.

The immutable old profile/approval contract, exact 100-row candidate pool and 60-publication
cap remain enforced. Five private MP4 deliverables are the external daily preparation task's
responsibility and not a bot-scheduling target.

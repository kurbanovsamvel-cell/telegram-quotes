# TASK-033 – two-link footer every 10–15 planned publications

**DEV / offline; separate exact SHA release required.** Owner's instruction on
23 December 2026: add a channel link and author website link under each randomly
chosen 10th–15th publication. The display is exactly one line:

```
Ссылка на канал | Сайт автора канала
```

- `Ссылка на канал` is a clickable label for exactly `https://t.me/psy_support_office`.
- `Сайт автора канала` is a clickable label for exactly `https://gestalt-online.ru/`.
- No raw URL or extra subscription prompt appears in the footer. For a selected
  standalone text publication, append the line after one blank line below the
  quote and author. For a selected picture publication, its caption consists
  only of this footer; **do not repeat the quote/author** already in the image.
  Nonselected pictures remain captionless. Five private 15-second clips are
  still private task deliverables, never scheduled by the bot or given the
  public Telegram footer.
- Use the official Telegram Bot API text link entities
  ([MessageEntity](https://core.telegram.org/bots/api#messageentity)),
  using exact UTF-16 offsets; `sendMessage` has `entities` and
  `link_preview_options.is_disabled=true` only for selected new text posts.
  `sendPhoto` has a caption and JSON `caption_entities` only if selected.
  No HTML/Markdown parsing, arbitrary URL parsing or untrusted link insertion.
  Raw quote text and special characters remain literal. If an exact footer
  will exceed Telegram's payload limit or duplicate an already-present footer,
  fail closed rather than silently omit or edit the planned payload.

## Immutable planned cadence

The existing TASK-032 30/30 picture/text ratio, 60 maximum, 100 candidate quotes
(50/50 attributed/original; 15/15 each published format), 12-minute interval and
hourly Moscow ranges remain unchanged. New plans use immutable profile
`msk-day-night-balanced-30-footer-v3`, with `footer_carry` recording the number
of planned slots after the last selected footer of the prior verified daily plan
(0–14; 0 when starting with no prior footer policy). A seed-derived independent
random generator chooses each gap of 10–15 planned publications. The first
selected footer of the next plan is picked conditional on the carry, so the gap
across days remains 10–15 in the immutable planned stream. If no day was
planned, it adds no slots to that stream. Initial activation begins at the
first new 10–15 planned publications.

The state machine validates every footer flag from the pinned profile, seed,
slot count and carry; when prior plan is available in the full journal it checks
carry against that plan. The compact checkpoint derives the carry from its
verified previous record before constructing the new plan. Each semantic digest
for selected posts binds the exact text/caption and two entities/URLs and, for
text, disabled link preview. Before any send, the service obtains the new footer
mode from the persisted slot's profile and verifies the rebuilt exact payload
against the immutable assignment. No post, footer or delivery is reselected after
the plan is committed. A skipped/expired publication can make the spacing among
**actually confirmed messages** shorter or longer than 10–15; never catch up by
changing a committed footer, violating quotas or sending a second attempt.
These are planned-slot intervals, not a guarantee of actual delivery intervals.

The earlier `msk-day-night-v1` and `msk-day-night-balanced-30-v2` and older
profiles, manifests format 1/2/3, catalog and variant hashes are unchanged for
replay. Existing legacy CTA behavior is retained for old generic plans; old
regular plans with no CTA, including today's Dec23 plan, reproduce their original
wire bytes/payload digests. TASK-032 format 3 public package remains the same:
exactly 30 approved picture variants and no videos. No footer text in CSV, image
files, or public content manifest; the versioned plan applies it at payload
preparation only.

## Deployment and verification

Follow TASK-032/TASK-030 protected PR and exact reviewed release process, with
separate owner approval and authenticated update of the existing pin. Do not
change today's pinned plan, history, state/witness, Secrets, rulesets, content
or inactive workflows. No forced publication; check the first normally due
confirmation and auto-successor. New policy requires no external subscription,
no new credential or API mode, and no new manifest fields. If a new footer day
is pinned, do not roll back to a binary unable to reproduce that profile and
payload. HOLD and fix forward if needed, or perform a separately approved
compatible rollback retaining all history.

Offline checks must include many seeded four-day sequences, literal special
characters/UTF-16 offsets, selected text and card wire payloads, unselected
captionless media, disabled preview only where supported, old wire/digest
equality, versioned state/rollover carry, dedup and wrong pinned payload guards.
No real Telegram send or public video export is a test.

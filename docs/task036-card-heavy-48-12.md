# TASK-036 – 80/20 future daily plan (DEV)

Effective Moscow date 2026-12-25, owner-approved new content uses format 4 and immutable profile `msk-day-night-balanced-48-footer-v4`: 60 planned slots, 48 cards (24 attributed, 24 original) and 12 standalone texts (6 attributed, 6 original). Candidate CSV remains exactly 100 unique rows, 50 attributed and 50 original; no card ID is also selected for text. All earlier profiles, approved bundles, pinned assignments and history remain unchanged. Day/night quota, minimum 12-minute spacing, deterministic footer carry every 10–15 planned slots, one send only, exact confirmation recovery and explicit owner-only unknown skip remain unchanged. Missed slots are not caught up; actual delivery count is not guaranteed.

## Preparation

Draft ZIP contains `content/posts.json` (100 exact same text/author pairs as owner-approved CSV), `variants.json`, and 48 distinct 1080×1080 PNG at their manifest paths, all exact digests. Private videos are separate and must not be copied to public pack; the converter ignores up to five private video manifest entries. Convert offline only after owner explicitly approves the exact CSV and archive SHA256:

`python scripts/prepare_approved_media_pack.py <draft.zip> <quotes.csv> <new-output-dir> --day 2026-12-25 --csv-sha256 <hash> --archive-sha256 <hash> --owner-approved --card-heavy`

Output is `quotes.csv`, `variants.json`, `approval.json` and 48 approved PNGs only. Approval format 4 exact fields: format, day, csv_sha256, variants_sha256, approved=true, text_only=false. Format 3 remains readable for old pinned days and old converter --balanced-cards remains unchanged. Live rollover requires format 4 starting Dec25; a stale or wrong-format pack is not approved for a new plan. Format 4 cannot be used before its effective date.

## Release and rollback

No workflow, token, rule, state or content change in DEV. Separately approve exact release SHA and independently approve exact new daily content. Read-only inspect of current format3 remains valid; activate only with ready checkpoint/witness and safe idle cutover. Existing plan stays pinned until its normal date rollover. After a format4 day is durably planned, do not roll back to an older binary that cannot replay the new profile. No history reset or forced duplicate sends.

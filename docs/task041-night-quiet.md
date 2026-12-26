# TASK-041 – quiet night and 40/60

Owner requested 26 December: 23:00–08:00 Moscow silence, 1–2 posts per
daytime hour, 40% cards (darker blue seasonal design), 60% text.
New immutable format 6 / profile `msk-day-quiet-balanced-8-short-footer-v7`
from 27 December. 20 assignments per day: 8 cards (4/4 attributed/original),
12 standalone texts (6/6). Ten single and five double daytime hours vary
deterministically with the content seed. Every daytime hour must be feasible
at initialization; late startup with no feasible slot in a daytime hour
fails closed. Twelve-minute minimum spacing, prior short footer and exact
bundle pin retained. The candidate CSV remains 100 (50/50); editorial review
keeps all originals humorous for the 50% humor target; no public videos.

At 23:00 on 26 December, the live entry point and scheduling service
stop publication even for existing v6 plans; frozen assignments, payloads,
history and prior manifests remain unchanged. Two unsent late slots are
retired with the previous checkpoint on approved daily rollover (no reuse).
Hourly session returns no night successor; cron fallback only 05–19 UTC
at minute 7 (08–22 MSK). A delayed/manual night session cannot contact
Telegram. A live-only 22:55 pre-CAS buffer avoids starting new reservations
close to the 22:58 strict transport cutoff. GitHub CAS has multiple bounded
requests but no combined deadline: an extreme delay still fails closed
with durable reservation for owner reconciliation. Pinned MTProto text/photo
timeouts are 30/60s and the strict send cutoff leaves over 120s before 23:00.
At 08:07 the daily approval must be present; the first real
slot is planned after the actual startup. Cron delay and missing approval
remain possible and must be monitored. No automatic catch-up. To prepare
the explicitly approved daily pack use:

```sh
python scripts/prepare_approved_media_pack.py ARCHIVE CSV OUT \
  --day 2026-12-27 --csv-sha256 EXACT --archive-sha256 EXACT \
  --owner-approved --card-quiet
```

Release only after owner approves exact branch and independently approves
the content. Do not reset state, delete archive or modify protected rules.

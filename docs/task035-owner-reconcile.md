# TASK-035 – explicit unknown-not-sent resolution (DEV)

An unknown Telegram outcome remains HOLD; a timeout alone never proves non-delivery. Only an explicit owner confirmation for the particular attempt permits the operator to skip it permanently. No retry, synthetic message ID, or plan regeneration.

## Procedure

1. Confirm exact current reviewed code, release pin, all branch protections, no active/queued publisher, and matching ready state/witness heads and digest. Confirm the owner explicitly checked non-delivery of the exact slot and attempt. Never infer from API timeout alone.
2. Before any mutation, use the pure `regular_checkpoint.reconcile_unknown_not_sent` with expected record, exact slot/attempt IDs, owner_approved=True, current UTC time and a unique run ID. Validate the candidate and then `expire_reconciled` on its exact record. Preserve both exact checkpoint bytes/digests and expected heads for audit and interruption review.
3. After independently approved release of code supporting those events, use the fixed CAS protocol and `RegularStore.reconcile_unknown_not_sent(expected_sha,...)`. Verify ready state/witness and exact next record. The original unknown is retained and owner reconciliation has no retry_after. No Telegram call. The live guard still HOLDs the intermediate rejected slot.
4. Use `RegularStore.expire_reconciled(new_expected_sha,...)` only with the same exact attempt and owner approval; verify ready state/witness and record. The expired slot retains its single attempt and never becomes eligible again. Ordinary CAS cannot authorize reconciliation or its expiry. Every prior event/assignment/index and the last confirmed message ID/time remain unchanged.
5. Inspect current approved content and the retained pinned plan. Only then activate the reviewed new SHA with the existing release pin format and one normal session. Missed slots expire under ordinary timing, never catch up. Require fresh authorization for subsequent unrelated unknowns.

Each step uses its own immutable journal append and witness/state CAS. If a CAS/readback fails, HOLD; do not assume completion and never resend. The confirmation-only TASK-034 automatic repair deliberately does not repair these manual transitions. Inspect exact before/after bytes and reconcile the pending witness only through reviewed operator procedure. If first step finished and second not started, resume only the exact expiry with fresh ready SHA. Rollback to old code after adding new historical events is unsafe until separately reviewed compatible code is available; never rewind live history.

## Photo deadline

Only regular approved photo requests receive a 60-second bounded HTTPS exchange deadline. Text, GitHub, legacy media, and regular other methods stay 20 seconds. One request, no retries, identical transport safety and target guards. This can reduce premature timeout but does not guarantee delivery or resolve an unknown outcome without owner verification.

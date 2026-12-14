# Reviewed-ID chapter repair (v0.16.5)

This is an operator procedure, **not an API route or automatic migration**. It is
restricted to `novelping/im-a-tameris-raising-a-zerg-calamity-really-too-much`:
1,090 existing saved chapter IDs plus the explicitly reviewed 62 missing IDs.
The source snapshot has 1,152 entries spanning labels 1–1,154; labels 144 and 937
are absent upstream and must not be fabricated.

## Gates and maintenance

1. Publish the compatible Android update first. Obtain coordinator approval and
   established authorized access to the actual AMP host before any server change.
   Do not add a remote execution/backup API or guess paths/credentials.
2. Record the target follow's prior enabled state and inspect active jobs. If any
   target job is queued/running/paused, stop and coordinate; this CLI never changes
   jobs. Check unrelated active work before choosing the brief service downtime.
   Temporarily stop **only this target follow** using the existing authenticated
   Stop following action. Do not clear its history or change unrelated follows.
   Verify it is stopped and no target job raced the action before deployment.
3. Deploy the compatibility release through the usual tested workflow. The target
   follow must stay stopped across restart, preventing an uncontrolled full-book
   check. Do not trigger archive/rearchive routes.
4. Prefer an existing supported host terminal/one-shot operation. Stop the actual
   AMP app for a short maintenance window before invoking the tool, so its source
   limiter cannot race the running server's requests. Do not import
   `quietleaf_service.app` or instantiate `ArchiveStore` in the operator process:
   its normal startup resets running job leases.
5. Confirm the real AMP app directory and effective archive/settings paths from
   the established host configuration, not this developer checkout. Preserve all
   unrelated job/follow/configuration state. If runner settings must temporarily
   change, capture only necessary nonsecret originals, document the exact restore,
   and restore/start the normal runner on **every** success/failure/cancellation.
   Do not leave a target follow disabled while blocked on access or publication.

The CLI's `--service-stopped` flag is an operator acknowledgement, **not proof** of
process state; verify AMP's actual stopped state separately. The tool also checks
current target follow/job state inside every short write transaction. Reads that
legitimately advance progress are never reverted, even if a maintenance guard fails.

## Reviewed plan

Transfer only the reviewed metadata plan privately to the actual host, not prose,
tokens or a development database. The UTF-8 JSON has:

- `source`, `bookId`;
- `chapters`: the full ordered source list of `id` and `title`;
- `baselineIds`: the 1,090 saved IDs established during investigation;
- `missingIds`: the exact approved 62 IDs, disjoint from the baseline.

Record its SHA-256 after review. The CLI requires that hash and compares the full
fresh source ID/title order with the plan. Any new/renamed/removed/reordered source
entry, changed title, unavailable chapter, unexpected stored ID or missing original
body stops the procedure. Inventory differences must be reviewed, not silently
added to the allowlist. Ordinals are corrected list positions; stable IDs never change.

## Commands on the verified actual host

Use the existing host service virtual environment. Below, `HOST_*` arguments are
**placeholders**, not guessed production paths; replace them only after verification.
All paths must be absolute. Keep the existing private settings file unchanged.
Backups contain private archive/progress data; use an existing private directory.
The backup filename must be new: the tool refuses overwriting an earlier backup.

```text
HOST_PYTHON -m quietleaf_service.chapter_repair backup --database HOST_DATABASE --env-file HOST_ENV_FILE --plan HOST_REVIEWED_PLAN --plan-sha256 REVIEWED_PLAN_SHA256 --backup HOST_NEW_BACKUP --service-stopped
HOST_PYTHON -m quietleaf_service.chapter_repair dry-run --database HOST_DATABASE --env-file HOST_ENV_FILE --plan HOST_REVIEWED_PLAN --plan-sha256 REVIEWED_PLAN_SHA256 --service-stopped
```

The backup uses SQLite's online backup API (including WAL), verifies `quick_check`,
and prints only its path/SHA-256, actual database path, book/body counts and
preservation hashes. Do not copy a live SQLite main file without its WAL.
Compare its actual book summary with the authenticated hosted metadata, and retain
the backup outside the active database. This backs up the archive SQLite only;
private-library originals remain untouched and are not part of this chapter repair.

**Return backup/hash and dry-run evidence to the coordinator before applying.**
Initially expect exactly 62 metadata additions and 62 missing bodies, no deletions
or ID changes, and 1,090 protected original bodies. On a partial retry, expect only
the approved remainder. After the coordinator confirms:

```text
HOST_PYTHON -m quietleaf_service.chapter_repair apply --database HOST_DATABASE --env-file HOST_ENV_FILE --plan HOST_REVIEWED_PLAN --plan-sha256 REVIEWED_PLAN_SHA256 --backup HOST_VERIFIED_BACKUP --backup-sha256 VERIFIED_BACKUP_SHA256 --service-stopped
```

No secrets belong in command arguments or output. The tool consumes only existing
permitted NovelPing settings, uses the normal adapter's HTTPS/origin/redirect/size
checks and no faster than its normal pacing, and stops on failures or visible
verification/login markers. It fetches only allowlisted bodies still absent.
It conditionally fills `body IS NULL` inside a transaction, never overwriting an
already saved copy; metadata-only rows do not pretend to be archived.

## Preservation, retry and restoration

- Metadata writes affect only chapter `title`/`ordinal` and missing chapter rows.
  Body writes affect only a still-empty allowlisted row's body/bytes/saved timestamp.
- The tool never writes books/addedAt, reading progress, activity, follows, jobs,
  configuration, covers or schema. A SQLite authorizer additionally forbids writes
  to those tables and all deletes.
- Protected original-body hashes include each original ID, raw body SHA-256, bytes
  and saved timestamp; the book hash covers its complete unchanged database row.
  They must agree with the consistent backup before and after repair.
- Progress is not restored from the backup or written by repair, so legitimate
  newer reads cannot be rolled back. Do not use a whole-database restore to undo
  a partial chapter repair; that could erase newer reads and unrelated work.
- On failure, saved additions remain durable; unfilled rows stay metadata-only.
  Output says `complete: false` and reports the remaining safe inventory when
  available. Investigate access failures privately; resume with the same reviewed
  plan and verified original backup only after the cause/gates are resolved.
- Restore the normal runner and verify authenticated readiness and saved-only
  metadata without progress writes. Compare original hashes/counts, and report
  any partial/unrepairable entries explicitly rather than calling deployment a repair.
- Restore only the target's originally enabled follow using the existing Resume
  action, as approved by the coordinator. Resume resets its backoff and makes a
  normal check due; it does not overwrite last-read/progress. Do not restore stale
  snapshots of its fields or change unrelated subscriptions.
- After successful server verification, the owner can install the published
  compatible Android APK and refresh **only this book's chapter index**. Do not
  delete the novel, progress or old downloads. Source chapter 90 stays selected by
  the same stable ID; its visible position changes from 84 to 90, and 91–93 appear
  before 94. Do not claim the physical phone was updated by this server operation.

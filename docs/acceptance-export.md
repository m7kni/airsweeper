---
kind: guide
reader: operator
---

# Export accepted results without original recordings

Use an offline copy of the old PostgreSQL queue to identify accepted results for
recordings whose originals are missing. A result folder alone does not show that
the queue accepted it. This export reads the queue, not recordings or results.

## Prepare the selection

1. Keep the original plan file byte for byte, including line endings. Find the
   exact release string used to seed it. Together they identify the queue.
2. Make a private JSON array of the missing recording stems. Remove only the
   final `.sigmf-meta` from each absolute metadata path in the plan. A basename
   without that suffix also works if it is unique across the plan. Do not list
   both forms. Get the expected count independently from the missing inventory.
3. Put the PostgreSQL connection string for the offline copy in a regular file
   you own, with mode `0600`. Use a role with read access only. Keep the plan,
   selection and output outside the checkout in a private local directory.
   Choose a new output name on a file system that supports hard links.

## Make the export

From the repository root, substitute your private file paths, release and count:

```sh
just export-acceptance '<plan-file>' '<release>' '<selection-file>' \
  '<count>' '<connection-file>' '<new-file>'
```

The command takes one read-only snapshot. It does not initialise the database,
start workers, change leases or copy loaded marks. If a control holds loading,
stop and ask the queue operator to check the hold. For a selection or acceptance
error, check the plan, release, missing inventory and queue snapshot together.
Do not lower the count or infer missing entries from files. An existing output
is never replaced.

On success, compare the artifact and closed store counts with your inventory.
Keep the JSON Lines file private. Its header contains the plan identity and
queue controls, and its rows include paths. It contains references, not the
results themselves. Keep the original plan, sealed result folders and closed
store for separate verification and import into a fresh database. Nothing is
sent or imported automatically.

## Restore into a fresh database

Use a separate, empty database with the search extensions installed. Set the
cluster settings to use that database, the original plan and release, and the
results root that holds the sealed folders. Keep the source read-only. Do not
seed or resume this plan.

If any selected entry comes from a closed store, run every step as the owner
of the private store and its folder. Otherwise, copy the frozen store into a
private local folder (mode `0700`) with file mode `0600`. You must own both
the copy and its folder. Do not change permissions on the original. Use the
same path for `STORE` throughout:

```sh
airsweeper cluster SETTINGS import-acceptance --acceptance EXPORT --expected COUNT --legacy STORE
airsweeper cluster SETTINGS verify --legacy STORE
airsweeper cluster SETTINGS load --legacy STORE
airsweeper cluster SETTINGS finalise --legacy STORE
airsweeper cluster SETTINGS load --legacy STORE
airsweeper cluster SETTINGS status
```

Omit `--legacy STORE` when all selected recordings have their own folders.
Import checks the plan, acceptance records, manifests, files and closed store
before installing the selected jobs. It leaves the plan paused. The other
ordinals are absent, not waiting for a worker. Check that the verified and
loaded counts match the independent selection, that there are no errors and
that the second load adds nothing. Check `errors` and `failed_ordinals` even
when the command exits successfully. The status `total` counts jobs in this
database. It must equal the selection count, not `plan_size`. Check that
`omitted` matches the rest of the original plan.

Keep the viewer, transcription, embedding and grouping jobs stopped until
the checks below pass. On an offline plan, `load` runs the two copy passes
in order: mark restricted copies, then confirm the clear ones. It repeats
both checks without changes before committing the batch. If either finds
more work, the transaction rolls back. Repeat the load after correcting the
cause. Allow space for the transaction and its write-ahead log. `finalise`
checks again before grouping. Do not run a separate grouping command
between these steps.

Compare `historical_calls` from the import with the historical call count
from `finalise`. Both count calls, not recordings. Older accepted results may
lack the observations needed to group a call. These calls keep their stored
playback state. They appear in Calls with a separate count and are not
regrouped. An ordinary load still needs both observations. Use a fresh
database for migration 0100 and keep the previous search copy intact.

Repeat the import with the same export after loading. It must find the exact
same jobs and leave the new load marks intact. This detects a missing job
that would not appear in the totals. The import checks foreign keys once
per store, including the shared closed store. It will refuse an inconsistent
store even if a manifest matches.

If you have independent totals from the previous load, compare them for
each selected recording, including minutes of coverage. A matching digest
does not tell you whether a row was assigned to the right recording before
the store was sealed. A recording with no signals can be valid.

Stop on any discrepancy. Keep the old database, results and export intact.
Do not select a newer attempt by hand, release the queue or read the recordings
again to fill a gap. This procedure is for a single plan without replacement
layers.

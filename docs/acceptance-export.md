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
uv run --locked --extra search python -m tools.export_acceptance \
  --plan '<plan-file>' --release '<release>' --stems '<selection-file>' \
  --expected '<count>' --dsn-file '<connection-file>' --output '<new-file>'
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

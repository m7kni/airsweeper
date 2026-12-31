---
description: Add finished recordings to a running shared harvest search copy, check the first result and restart an interrupted batch.
kind: guide
reader: operator
---

# Read new recordings as they finish

Run one batch or keep checking for new SigMF pairs. The viewer can stay up.
It sees each accepted recording when the loader commits it, not the whole
batch at once.

## Set up one reader node

Start with a working [shared harvest](shared-harvest.md) and its dedicated
search copy. Use the worker environment with the search extra and the
[readers you need](operations.md#plan-a-shared-harvest). Use one supervisor
with enough memory and threads to read any of your channels. It runs the
workers itself. Do not start another supervisor on these plans.

Use the node settings as a template. Keep the absolute `plan` setting. The
service substitutes its own plan path in each private copy of the settings.
Set `release` to identify the installed reader build. Keep the same database,
mount paths and node name across restarts. Keep the connection file private.

Mount the recording tree read-only. Give each recording a unique, permanent
name. Close the `.sigmf-data` file or indexed `.sigmf-data.zst` archive before
publishing the matching `.sigmf-meta` atomically, for example by rename or
hard link. A quiet file is not a finish signal. Do not use a producer that
publishes metadata while still writing samples. Keep the worker spool, results
and a persistent owner-only state folder outside the recording tree. The state
folder needs file locks and symbolic links. Back it up with the plans, results
and database.

## Connect a continuous recorder

Set up `python -m airsweeper.continuous` as in the [invented recorder example](telemetry.md#check-continuous-recording).
Choose a sample rate in whole kS/s, up to 50 MS/s, for the shared harvest
planner. The recorder stages captures under `continuous/recordings` inside
its `--data` directory. Point `python -m airsweeper.harvest.ingest` at a
read-only mount of the recorder's `--destination`, not at the recorder's
local spool. The commands below use `/input/recordings` for that mount.
Make sure the worker's account can read both files of each pair.

The destination receives indexed, lossless `.sigmf-data.zst` archives and
matching `.sigmf-meta` descriptions in the same directory. Pass the pairs to
ingest as written, without unpacking or renaming them. The recorder makes the
verified samples visible first, then publishes the matching description. An
ingest pass during the transfer leaves the unfinished pair for a later pass.

## Run and check a batch

Use the worker's Python environment. Substitute your paths:

```sh
python -m airsweeper.harvest.ingest /config/node.json /input/recordings /work/ingest
```

The service scans up to 100 new pairs by default. Set `--limit` to change
that number. Use `--reader`, `--channel` and `--detectors-only` as for
`cluster-plan`. An empty scan counts only for those options and release.
A recording already in the search copy keeps its original plan and reader
results. This command adds recordings, not replacements.

The first recording with channels gets a plan of its own. The service checks
the sealed result, loads it and compares the stored totals. Only then does it
seed a plan for the remaining recordings with channels. The service prints
the plan key at each step. Use that key to check the queue:

```sh
plan='<printed plan key>'
node="/work/ingest/$plan/node.json"
airsweeper cluster "$node" status
```

Look for `loaded` equal to `total` and no errors. A later pass with nothing
to read prints `No new finished recordings.` To keep checking, run this as
a foreground service under your process manager:

```sh
python -m airsweeper.harvest.ingest /config/node.json /input/recordings /work/ingest --interval 60
```

The interval is in seconds after a successful pass. An error stops the service
with a non-zero exit. Keep logs and state private.

## Recover or upgrade

Restart with the same command after an interruption. Before a batch has a
saved plan, a restart may scan again. After that, `active.json` points to the
plans. The cluster recovers unfinished work and skips committed loads. Do not
remove the state folder or edit a saved plan.

If the first result fails, the other readings stay on hold. Check `status`
for the error and ordinal. Fix the cause, then for a failed job run
`airsweeper cluster "$node" retry --ordinal 1` using the reported ordinal.
For a digest mismatch, restore the exact sealed result from a trusted backup
or use `airsweeper cluster "$node" reject --ordinal 1` to queue a replacement.
Clear any intentional pause only when ready. Restart the service to repeat
the checks. Do not seed or release the remaining plan by hand.

Finish the active batch before changing releases. Stop between passes, update
the worker and its `release` setting together, then start again. New plans
sit beside the previous ones. If an upgrade interrupts a batch, restore its
original image and settings to finish it first.

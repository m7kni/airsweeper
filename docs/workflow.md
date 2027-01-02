---
description: Follow a recording from the radio through scan, plan, harvest and load to the viewer, and see where a failure stops it.
kind: explanation
reader: operator
---

# From recording to search

This page follows one recording from the radio to the viewer. Each step saves its result before the next one starts, so you can stop between steps.

![Two rows of steps with failures held back. In the first row, Record saves SigMF pairs and passes samples to Scan. Scan fills catalogue.db and passes findings to Plan. Plan saves a plan file. A recording whose scan is incomplete is refused and left out. You seed the plan and resume the queue to reach Harvest in the second row. Harvest saves sealed results. Accepted results go to Load, which fills PostgreSQL. Committed results can be searched, played and mapped in View. If a reader fails, the job stops in error and nothing from it is loaded.](images/workflow/overview.svg)

| Step | Command | Question it answers |
| --- | --- | --- |
| Record | `airsweeper record` | What was on the air? |
| Scan | `airsweeper analyse` | Where are the signals and what type are they? |
| Plan | `airsweeper cluster-plan` | Which readers should run on which channels? |
| Harvest | `airsweeper cluster` | What do those signals say? |
| Load | `airsweeper cluster` with `consume` | Can I search it? |

A scan names signals. It does not save calls or messages unless you change which [kinds of content](law-and-privacy.md) it stores. A harvest decodes the chosen channels in full and takes much longer.

You can stop after the scan and use the [built-in web page](web-page.md), which reads `catalogue.db`. The [viewer](viewer/setup.md) reads the PostgreSQL search copy, so it shows harvested results only after they load.

## Scan

![A recording is scanned in two stages. Prepare surveys the spectrum to measure the noise, then compresses the samples, checks the copy and drops the raw one. Examine finds candidates above the noise, asks the detectors about each one, then names and stores it, or stores it as unknown. If a detector crashes, the scan notes which one, leaves it out and examines the recording again. If a stage keeps failing, the recording is marked failed after three tries.](images/workflow/scan.svg)

!!! warning "A scan replaces the raw file"
    Once the compressed copy passes its checks, the scan deletes the raw samples in its data folder. To leave your originals alone, [import](operations.md#import-recordings) them into a separate data folder and scan that.

An unknown signal is a result too. It stays in the catalogue, so a later release can [analyse it again](operations.md#analyse-again).

A detector error does not stop the scan. The other findings are kept and the error is stored beside them.

### Recording states

![A recording starts as ready. A claim moves it to preparing, and a checked archive makes it prepared. A second claim moves it to examining, and stored results make it done. An error or restart sends preparing back to ready and examining back to prepared. A third error in either stage makes it failed. Reanalyse sends a done or failed recording back to prepared. Removing the samples of a done recording makes it removed, and its results stay.](images/workflow/recording-states.svg)

A failed recording keeps its samples. If it failed before it was compressed, `reanalyse` sends it back to ready instead of prepared.

## Plan

![The planner first checks the scan. A failed scan, or one that no longer matches the recording, leaves the recording out until you scan it again. In a trusted scan, each signal is checked. An unknown signal, or one with no reader, is skipped. Readers are chosen by signal type for the rest. Your rules then add channels and exclude others, and the plan is saved. A recording with no channel left is not in the plan.](images/workflow/plan.svg)

The planner gives a reason for each recording or signal it leaves out. Read them before you start: a signal that is not in the plan will not be decoded. Add the channel yourself if you know what it is. The plan does nothing until you seed it into the queue.

See [plan a shared harvest](operations.md#plan-a-shared-harvest) for the options. You can also [leave the scan to the workers](operations.md#start-reading-before-all-scans-finish), but then you cannot review the choices before the harvest starts.

## Harvest and load

![A job starts as ready in a paused queue. After you resume the queue, a worker claims it and holds a lease while it is running. An accepted digest makes the job done, which means its results are sealed. Loading them into the search copy makes it loaded. A stop or early crash sends a running job back to ready. A reader error or third crash moves it to error, where it needs a decision. Retry sends it back to ready. Reject sends a done or loaded job back to ready.](images/workflow/job-states.svg)

One job reads one recording. If any reader in the job fails, none of its results are accepted. Find the cause before you retry it. Loaded is a mark on a done job, not a separate state in the queue.

The loader adds one recording at a time in a single transaction. The viewer never shows half of one.

See [run a shared harvest](shared-harvest.md) for the commands. To scan, plan, harvest and load new recordings as they arrive, use the [reader service](ingest.md). For a few known channels on one machine, a [local harvest](operations.md#check-known-channels) needs no PostgreSQL.

## Check that nothing was missed

Compare these counts after a run:

1. Every recording is done, with no detector errors. Look into any that are failed.
2. Every scanned recording is in the plan, or the planner gave a reason for leaving it out.
3. Every job is done. None are in error or still waiting.
4. Every done job is loaded.

The [diagram sources](https://github.com/m7kni/airsweeper/tree/main/docs/images/workflow) are beside the pictures. [Archify](https://github.com/tt-a1i/archify) draws them.

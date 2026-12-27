---
description: Compare a second reading of an invented paging clip with the first one.
kind: guide
reader: operator
---

# Decode a generated clip again

This local demonstration is off by default. Run `just viewer-check redecode` with the [browser check tools](testing.md) to make a temporary search copy, clip set and viewer. The check uses generated samples, not a radio or a recording from the air.

For a separate test viewer, keep the listener on the loopback address, set `synthetic_redecode = true` under `[viewer]` and set up the [edit connection](edits-and-backup.md) and [clip folder](files.md). Run `airsweeper viewer migrate` before starting that viewer. Wait for the worker to catalogue the test set. No decode runs until you ask. Only the two-second paging example made by the test is accepted. The viewer compares every sample with the generator's output. A stored spectrum alone has no samples to decode.

Open an item's **Decode again** section. Choose the interval in milliseconds from the start of the clip, the tuning offset, the decoder and the polarity. **New listen** plays the interval in AM or FM without replacing any saved audio. **Cancel run** stops publication at the next job step. A reader already running can finish its bounded step first.

The table marks differences with ≠. A reader that found no checked message reports no match. A reader that stopped with an error reports a failure instead. **Adopt text as correction** saves an edit, not a change to the original message.

The viewer keeps the clip reference, settings and reading with its jobs. The panel offers completed readings from the ten latest permitted attempts. The worker checks the clip again before reading it, and the panel checks permission again before showing a result. This example does not process whole recordings.

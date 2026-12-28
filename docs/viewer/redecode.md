---
description: Read a stored paging clip again and compare the results without changing the original.
kind: guide
reader: operator
---

# Decode a paging clip again

Set up an [edit connection](edits-and-backup.md) and a [clip folder](files.md). Run `airsweeper viewer migrate` before starting the viewer. Wait for the worker to catalogue the clips. No decode or new listen starts automatically.

By default, reading a clip again is only available when the viewer listens on loopback. To enable it in a container that listens on all interfaces, set `AIRSWEEPER_ALLOW_REDECODE=true` in the viewer container's environment. Only do this if everyone who can reach the viewer is trusted. The viewer has no login, and anyone who can reach it can request new readings and see their results. Set `AIRSWEEPER_ALLOW_REDECODE=false` to turn it off even on loopback. An edit connection is required either way.

Open **Decode again** on a POCSAG or FLEX message. The viewer offers only clips that the item may download and that have no silenced sections. A stored spectrum alone has no samples to decode. Encrypted messages, protected bodies and excluded types are not eligible.

Choose a clip between 100 milliseconds and 8 seconds, sampled at 16 to 48 kHz. Start and end are in whole milliseconds from the start of that clip. The controls initially cover all its complete milliseconds. Choose POCSAG or FLEX, normal or inverted IQ and an offset from the clip centre of at most 3000 Hz in either direction. If Normal IQ finds no match, try Inverted IQ. A run checks only the selected polarity; sweep detection still accepts either. **New listen** plays the interval in AM or FM without replacing saved audio.

**Run decoder** queues one reading. **Cancel run** stops publication at the next job step. A reader already running can finish its bounded step first. Each run reads at most 384,000 complex samples. The decoder runs in its own process with limits of 1 GiB of address space, 6 seconds of CPU time and 10 seconds of elapsed time. No external service is needed.

For FLEX text, install multimon-ng with FLEX_NEXT on the viewer worker's executable search path. A checked FLEX signal can have no text, for example if it carries an idle frame or if the clip ends before the full page. The viewer shows text only from a checked phase that it can match to a frame of the selected polarity. It does not return recipient addresses from the new reading.

The table marks differences with ≠. A reader that found no checked signal reports no match. A reader that stopped with an error reports a failure instead. **Adopt text as correction** saves an edit, not a change to the original message.

The viewer keeps the clip reference, settings and reading with its jobs. The panel offers completed readings from the ten latest permitted attempts. The worker checks the clip again before reading it, and the panel checks permission again before showing a result.

`just viewer-check redecode` tests the panel with two generated clips in a temporary viewer. It does not need received material or a radio.

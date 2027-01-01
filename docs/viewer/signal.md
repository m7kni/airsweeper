---
description: Addresses of the airsweeper viewer for stored spectrums, spectra and traces drawn from raw clips, and SigMF downloads.
kind: reference
reader: integrator
---

# Spectrums and raw clips

The stored spectrum shows a recording at a fixed resolution. A raw clip holds the samples of a short stretch, so it can be drawn again with other settings. The viewer prefers [clip sets](clip-format.md) in `viewer.roots.clips`.

For a prepared survey recording with no clip set, the viewer can also use the original archive and saved spectrum. Set the clips root `prefix` to the data directory as named in the search copy, and `folder` to its local mount. The stored path must point directly inside that prefix's `recordings` folder. The viewer reads the matching archive and sidecar from `recordings` and the waterfall from `spectra`. It leaves both directories unchanged. Raw cuts are short, at the original sample rate, and are offered only where the entire cut passes the sample policy. A known missing or unusable clip set does not grant access to the original.

Every reply names its `source`: `stored` or `raw`.

## Unknown signals

Choose **Survey groups** to see groups from the latest [saved survey](sweep.md). Select a group, then a frequency to see its visits. Follow a recording link to the observations. The totals count signals, not visits. The **Groups** tab instead compares recorded bursts. Its filters and manual changes do not affect the survey.

`/api/v1/unknown/survey` returns groups by size and the count of ungrouped signals. Keep the returned `snapshot` when following `after` or opening a group by `number`. A group number belongs to one snapshot. Publishing the same survey again reuses its links. A null `ungrouped` means the import did not include group data, not that every signal had a match.

`/api/v1/unknown` lists clear unidentified signals. Run `airsweeper viewer migrate` with your viewer configuration and let the worker index the recordings first. While `loading` is true you may see only part of the list. The separate `view=faint` lists energy bursts from the harvest, not empty windows or items you can tag.

For an existing harvest, run `python -m airsweeper.harvest.cluster NODE.json indexes` as the loader to build the time index for faint energy. Replace `NODE.json` with your node configuration. Stop the old viewer and worker before running `airsweeper viewer migrate`. The migration releases the space used by the old copy of faint bursts and keeps clear signals and membership changes. Start the updated viewer and worker together.

In **Groups**, sort all groups by their matching readings. Frequency and bandwidth use the lowest matching value in each group. **Clear signals** and **Faint energy** page newest first. **Sort this page** changes the order on the page without changing which readings it contains. A short or empty page can still lead to more results. In the API, follow `after` with the same filters and sort until it is null.

Use the start and before times in the viewer's chosen time zone. The start is included and the end is not. The receiver name is an exact match; the list suggests names from the current result page. **Repeating only** uses the group evidence on **Groups** and a measured repeat interval on **Clear signals**. Faint energy can have measured periodicity, but it has no repeat interval filter.

Open a row's time to see its details, then choose **See the signal** to open Workbench. A faint burst has measurements and a place in the recording, but no search item to tag.

Occupied width (`occupied_hz`) measures energy within the channel. It is not the channel width. Spectral line spacing (`line_hz`) measures the separation between lines; it does not identify a signal. Both take a value in Hz or an inclusive range, including a single bound such as `100..` or `..500`. Faint energy also accepts `levels` (a number or range) and `has_periodicity=1` or `0` (measured periodicity present or absent). Its `detail` contains only recognised periodicity and unverified fragment facts, not the full loader record.

For spectral line spacing, use a range around the value you expect, such as `450..550`. In the filter form, enter its ends in Min and Max. A single API value matches exactly.

Existing indexed clear signals gain these fields when their recording next refreshes. The upgrade does not reset old rows or queue a backfill. A full reset can be expensive on a large copy and is not automatic. Prefer to refresh only recordings whose measurements you need.

The list leaves out readings that a known signal, a clock or other lines explain. Select **Show explained** to include all of them, or select a category to see only readings it explains. Its count is for the whole copy, not the current filters. In the API, use `explained=1` to include all explanations or pass a `category` from the response. Each explained reading has an `overlap` with a `reason`. When a signal explains the reading, `recording` and `key` identify it, `protocol` gives its type and `offset_hz` says how far the reading lies above it. The last three reasons name no signal, so these four fields are `null`.

| Reason | What it means |
| --- | --- |
| `overlap` | A checked signal at the same time and frequency. An AX.25, FX.25 or IL2P frame counts for as long as its own octets take at its speed |
| `measured` | A QAM burst or polled call measured in a clip at the same time and frequency. It has no passing check |
| `packet` | The reading starts and stops with a checked Si443x, paired-tone or LoRa packet beside it. The limit is 300, 160 or 400 kHz on either side. The reading must last at least 40% of the packet and stay within 10 ms of both its ends |
| `sideband` | The reading lies 3 to 6.5 kHz above a measured 12-cell pulse train, while the train is on the air. The harvest does not store these trains yet |
| `steady` | A line without data that never stops and fits a harmonic of a 25, 27 or 148.5 MHz clock. `clock` says which |
| `receiver` | The same, but one or three tenths of the sample rate from the centre. The receiver's own clock leaves lines there |
| `together` | A line without data that stops and starts at the same moments as at least three others, spread over 100 kHz or more |

A checked overlap comes first, then a direct measurement in a clip, then the nearest packet or train, then a steady line, then lines that break off together. The reading stays unknown and the harvest's own rows do not change. The worker rebuilds the reasons from those rows, so removing a rule brings the readings back.

Load the original before its clips. Keep the folder names in the [clip format](clip-format.md) and let the worker catalogue the set. The link uses the full plan, ordinal, attempt and clip key. The worker checks the times and tunings of both recordings. It compares each result on its own clock and opens the result in its own recording. Loading, replacing or removing a clip result changes the explanations on the next refresh.

A steady line is a carrier with no measured symbols or repeats that fills at least 90% of a recording of 20 seconds or more. A beacon, a broadcast or an idle base station can look exactly like that. The clock is what sets the line apart, so a steady line that fits none stays in the list. So does a line within 9.375 kHz of any checked signal in the recording or any of its linked clips. A transmitter on the same frequency would fit the clock too.

Lines that break off together share one cause, such as a device nearby that switches or a gap in the recording. Each needs at least eight breaks and must be on for at least half of its time. Another line counts when it lies at least 12.5 kHz away and has 80% of the same breaks, within 12.5 ms at both edges. A line beside a checked signal stays in the list here too.

Faint energy leaves out likely noise. `hidden` counts the matching rows that this page passed over, and `noise=1` includes them, each with `noise.above_window_db`. **Show likely noise** does the same on the screen and stays in the address. Nothing stored changes.

A row is likely noise when it is at most 100 ms long, the mean of its window is under 4 dB over the noise, and it is less than 1.5 dB above that mean. The rule is only for rows that carry the mean strength of their window, as earlier harvests stored them. A row with its own strength, or without a stored level for its window, is never marked. Some marked rows are weak real signals. The hourly totals in `/api/v1/summary/counts` still count every row.

A page passes over at most 1,000 rows to find 50 to show, so it can be short or empty in a noisy hour.

Use `view=groups` for one card per group. The viewer ranks the matching readings across all pages. A measured repeat period or separate bursts come first, then a clear pattern, higher peak strength and more matching readings. Open **Latest measurements** for the precise values. Select the modulation to filter by it. Open a card with `group` to compare all its members with the newest reading, including members outside the filters.

The viewer keeps a recorded signature. For unlabelled signals it starts with frequency, modulation and rounded symbol rate or width. Some harvest labels include the tuning itself. For these and unlabelled signals it also compares readings in the same recording. They must be less than 3,125 Hz apart, overlap for at least half the shorter burst and agree on measured shape. Missing measurements give no evidence of agreement. Each match is direct, so small steps cannot lead to another channel. The worker revisits existing groups after migration.

`view=moves` compares each recording with its last load, using the item key and recording. Rebuilding the derived tables starts a fresh baseline. Hand moves and names belong to [edit history](edits-and-backup.md), so rebuilding does not erase them. A preview freezes the members for a one-off edit. A rule instead uses search conditions and can include signals outside the group.

### Find similar waveforms

This optional check compares short stretches of raw signal, not names or identities. It runs on the local CPU. It is off by default and is not installed in the container.

1. In a source checkout on Linux, run `just setup-waveform` to install the pinned wheels in a separate environment using the Python version in the [waveform manifest](https://github.com/m7kni/airsweeper/blob/main/tools/waveform/pyproject.toml). Run `just check-waveform` to check the model with invented signals.
2. [Prepare narrow clips](clip-format.md#prepare-clips-for-unknown-signals) and set `viewer.roots.clips`. In the configuration used by the viewer and its worker, set `waveform_directory` under `[viewer.ml]` to the absolute path of `tools/waveform` in that checkout. This is a program directory. Only use a copy you trust.
3. Restart both processes. The worker indexes up to 16 bursts at a time. To catch up by hand instead, stop the worker and run `airsweeper viewer waveforms --config viewer.toml` with your configuration file.
4. In **Unknown signals**, choose **Find similar waveforms** on an indexed burst. The list shows up to five neighbours. A similar shape is not a confirmed match and does not change a group or a label.

A burst needs a complete, available clip and at least 8,192 usable samples at 48 kS/s. The worker retries missing cuts after a day or when the clip set changes. It stores vectors in the local viewer database. Samples never go to a service. Remove the setting and restart both processes to stop indexing and hide the suggestions. This does not erase the index.

## Places

A place is an item, or a frequency and a range of a recording. The same addresses exist below both.

| Start of the address | Settings |
| --- | --- |
| `/api/v1/items/KEY/` | `recording` if the key is in more than one. `first` and `samples` for a part, or else the whole clip counts |
| `/api/v1/recordings/UID/` | `frequency` in Hz, `first` and `samples`. All three are needed |

`first` and `samples` count samples of the recording from its start.

| End of the address | Answer |
| --- | --- |
| `clips` | The raw clips of the place, the best first, or `why` there is none |
| `redraw` | A spectrum |
| `trace` | Strength, frequency and phase over time |
| `measure` | A waterfall and frequency trace from one uninterrupted raw clip |
| `clip.sigmf-data`, `clip.sigmf-meta` | The clip as a pair of SigMF files |

`clip=ID` picks one of the clips in the list. The ID comes from the content. If a newer clip has taken its place, the answer is `clip_changed`, so two requests with one ID never mix two clips.

An unknown setting is an error.

## Redraw

| Setting | Limits | Without it |
| --- | --- | --- |
| `low`, `high` | Hz, inside the usable width of the clip | The usable width |
| `size` | A power of two from 64 to 65536 | At most 1024 |
| `overlap` | 0 to 0.95 | 0.5, or 0 for a very long clip |
| `window` | `hann`, `hamming`, `blackman` or `rectangular` | `hann` |
| `average` | 1 to 4096 transforms for each row | As many as give at most 1024 rows |
| `level_low`, `level_high` | -200 to 20 dB, 10 dB or more apart | -150 and 0 |

A picture has at most 2,097,152 values, and at most 67,108,864 samples go through its transforms. An overlap counts samples again. Beyond that the answer is `too_much`.

| Field | Meaning |
| --- | --- |
| `values` | One byte for each value in base64, row by row. Rows are time, columns are frequency |
| `level_low`, `level_step` | The level in dB is `level_low` + `level_step` × value |
| `reference` | `full_scale`: a line at full scale of the receiver has 0 dB. `original_value`: the set does not say what full scale is, so 0 dB is a line with amplitude 1 |
| `low_hz`, `bin_hz` | The middle of the first column, and the distance between columns |
| `first_row_second`, `row_seconds` | The middle of the first row in seconds of the recording, and the distance between rows |
| `resolution_hz` | How wide a pure line looks, which depends on the window |
| `resolution_seconds` | How much time one row looks at |
| `first`, `samples`, `start`, `seconds` | What the picture really covers |
| `whole` | `false` if the clip holds only a part of what was asked for |
| `silent` | Parts that were stored as silence |

A range that is shorter than one transform grows to one.

## Without a raw clip

`redraw` and `trace` then give the stored spectrum of the place in the same fields, with `"source": "stored"` and its own resolution. `why` lists the reasons, each with a `code` and a `message`.

| Code | Meaning |
| --- | --- |
| `outside` | There is a clip, but it does not reach this time or frequency |
| `file_missing`, `folder_missing`, `file_changed`, `file_unreadable`, `file_refused`, `bad_format` | The files of the clip cannot be used |
| Others | See [the reasons of a clip set](clip-format.md#reasons) |

If there is no stored spectrum either, `source` is `null`.

The viewer takes the finest level that gives at most 1024 rows and 1,048,576 values. If even the coarsest level gives more, it joins neighbouring rows and columns and gives the mean of their power. `joined` says how many `rows` and `columns` of the level are in one of the picture. It is 1 for both if nothing was joined. `row_seconds`, `bin_hz` and both resolutions are those of the picture. If that takes longer than five seconds, the answer is `too_much`.

## Trace

`width` is the width of the channel in Hz around the frequency of the place, and `points` is from 1 to 4096. The three lists `strength_db`, `frequency_hz` and `phase_radians` come from the same filtered samples of one clip. The phase is that against a steady carrier on `centre_hz`. A value is `null` where the clip is silent. A trace covers at most 4,194,304 samples of the clip.

A redraw or trace with more than 65,536 silent parts gets `too_much`.

## Stored spectrum

| Address | Answer |
| --- | --- |
| `/api/v1/recordings/UID/spectrum` | The levels, the scale, the size of a tile and the gaps in the recording |
| `/api/v1/recordings/UID/spectrum/LEVEL/PLANE/ROW/COLUMN` | One tile, with one byte for each value. The header `signal` holds its fields as JSON |

Rows and columns count tiles from 0. A tile is compared with its own digest, so only its bytes are read. A set without `tile_digests` gets the answer `spectrum_unchecked`.

## Download a timed channel

For a timed cut, zoom the **Workbench** to the signal and choose **Download visible range**. For precise edges, open **Measure this range**, set the start and stop samples and the lower and upper frequencies, then choose **Download between cursors**. The stop sample is not included. A picture alone is not enough. The range must fit in one continuous original or one complete retained clip. The viewer checks the whole source band before cutting.

Unpack `cut.tar` and keep `cut.sigmf-meta` and `cut.sigmf-data` together. The 100 MB limit includes the plain tar headers and padding. The viewer shifts the channel to zero and filters and resamples it as complex 32-bit floats. The metadata gives the usable channel width in `airsweeper:usable_hz`, which can be less than the sample rate. The capture starts at sample zero and gives the centre frequency and start time of the cut.

A timed download includes the time and frequency bounds of each overlapping signal with a recognised type label. For an original, the viewer reads the matching visit from the survey catalogue beside the recording folder, if present. For a retained clip, it uses the clip’s saved annotations. Without those sources the annotation list is empty. The cut contains no recording name, receiver details, identities, message text or notes.

For the API use `/api/v1/recordings/UID/cut.tar` with `first` and `samples` on the recording clock, `low` and `high` in whole Hz and `frequency` inside the channel. Supply `clip` to require a particular retained clip and `guard` to keep the restrictions of a selected item.

## SigMF files

Use `HEAD` on `clip.sigmf-data` to get the size and ETag without downloading samples. To resume a transfer, send one `Range` in bytes of the uncompressed file and the ETag in `If-Range`. A different clip gives a fresh whole file rather than a piece of the wrong one.

Save both files under the names that the viewer gives them. The samples are not compressed.

The metadata holds the facts of the clip and what the decoders read when it was made. What you wrote about its items is only in `airsweeper:owner_notes`: notes, tags, favourites and corrections, each with the key of its item and its place in the clip. A stored path is never included.

## What is never shown

A clip is wider than the channel that it was made for. The viewer shows or sends it only if nothing in its whole band is [encrypted](clip-format.md#encrypted-samples) or [left out by frequency](clip-format.md#left-out-by-frequency). One such channel rules out the whole clip. A clip that holds only the open control slots of a TETRA carrier is shown for the control messages in it.

The stored spectrum has levels and no samples. It covers all frequencies, also those of encrypted calls.

## Workbench

The address keeps your zoom and picture settings. When you pan or zoom, the last picture stays aligned to the recording while the new view loads. Overlapping parts remain visible; newly exposed parts can be blank.

Select **UK band plan** to show the bands on the picture and a table of their full frequency ranges in the current view. The table follows the view as you pan or zoom. Point at a mark to see the items beneath it; press Escape to dismiss that list.

**Measure this range** and **Workbench** carry the sample interval, frequency bounds and picture colours between screens. Measure uses whole-Hz cursor bounds, so a view between adjacent hertz opens the nearest 1 Hz range inside the clip. The viewer checks that the requested clip still covers the range and can still be shown.

Links to one item carry its public key and recording, so they survive a reload and do not pick a different reception. A link can also give `first` and `samples` to open an exact interval on the recording clock, such as a missing picture line. These counts select the view; they do not grant access to raw samples. The overlay uses the recording sample clock like the tiles, with a time offset only when the copy has no start sample. Full views count starts in time and frequency cells. Detailed views show a box only when the length is known. Folding groups routine frames on the same channel into display marks without claiming their bytes match.

The raw outlines are a bounded sample of the clips in the view, not an inventory. The clip policy checks them before they are drawn. A raw redraw checks again and only replaces the stored picture when it covers the view. A stored picture cannot be used to recover samples.

[The waterfall core](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/viewer/static/core/waterfall.js) maps between plot and recording coordinates and paints a picture at its own resolution. A display mark is not evidence of a measured length, a symbol rate or a retained clip.

## Measure and compare

Open a complete raw clip in the workbench and choose **Measure this range**. You can also start from one result or pin two results as A and B. Time runs down the picture. Drag the lines or type the recording sample numbers and frequencies. The stop sample is the first one outside the interval.

The `measure` request takes the same `low` and `high` limits as `redraw`. It returns the selected clip as `retained`, a waterfall as `image` and the frequency part of the full 4096-point `trace`. The waterfall averages more transforms on long spans. Its rows do not set the cursor positions or change the trace resolution. Shorten the span to see finer timing detail. If the range cannot be measured, check `why`. The viewer never substitutes a stored spectrum here.

Open **Inspect samples** to see amplitude, frequency, phase and the IQ constellation. Choose FSK or ASK. The most common time between transitions suggests a symbol rate. Repeated symbols can make the estimate too low. Use the eye diagram to check it or enter a rate in baud.

**Keep for comparison** saves one slice in this panel. Adjust alignment in bits. Highlighted ones mark differences and dots fall outside the overlap. Each transform acts on the current bits. For fields, `TEMP:12s` reads a signed 12-bit number, most significant bit first. Use `h` for hex, `u` for unsigned or `b` for bits. A matching checksum does not prove a decode. A bookmark does not keep the bits.

**Listen to clip** plays a fresh preview of up to 30 seconds from the selection. In the item panel it starts at the beginning of the stored clip. Choose a modulation first. The preview uses only the bandwidth in the stored clip. In particular, WFM cannot restore frequencies missing from a narrow clip. Starting a preview pauses the viewer player. Resume the original yourself afterwards.

**Run all readers** uses the same permission setting as a second reading. It sends the selected time and frequency to `POST /api/v1/recordings/UID/read-clip` with the clip ID and any item guard. Choose normal or inverted polarity. The isolated readers return their checked evidence, not message text. A reader may aggregate several frames in one result. You can add a version 1 `2-fsk-length-u8` packet rule as TOML. Its matches are measurements, not decoded messages. The [local packet commands](../listen.md#test-a-local-packet-rule) also accept version 2 rules. The request accepts continuous cuts of 64 to 524,288 stored samples at 16 to 256 kHz, up to eight seconds. It does not add a history entry or replace the original reading.

Count the symbols yourself. Entering the count divides the selected interval equally. The estimate divides that count by elapsed time. The displayed margin allows one trace resolution interval at each end. It cannot account for a wrong count. If those intervals overlap, shorten the view to see whether the trace can show finer detail.

The offset is in milliseconds from each clip's start. You can lock the offset, span, frequency width and contrast separately. A lock starts from A, then **Apply** on either side changes both. If a range would run past either clip, shorten the span or reduce the offset. Each side keeps its own cursors. SigMF downloads contain the whole clip.

Use **Current view** to share applied settings, cursors and counts. **Source pair** opens the original two signals with fresh settings. Only a saved bookmark includes your note and has a **Permanent link**.

## Bookmarks

**Save bookmark** writes a snapshot to the viewer's edit history. Keep the permanent link or reopen it from History. Saving again makes a new link. A fresh decode can move the item link but not the recorded sample bounds. A bookmark does not keep the samples alive or override a later restriction on the clip.

For a saved view, the recording, frequency and sample range locate the clip even when a new decode no longer overlaps it. On the recording addresses, `guard=KEY` adds the current item's access checks to the checks on the range. Include it on every request for an item bookmark, including downloads. It never changes the sample range or grants access.

`POST /api/v1/bookmarks` saves the note, locks and one or two views. `GET /api/v1/bookmarks/ID` reads them. Each view keeps its recording, optional item key, clip identifier, sample and frequency bounds, cursors, contrast and optional symbol count. This uses the [existing edit connection and backup](edits-and-backup.md).

To include the saved selection, pair the SigMF samples with the annotated metadata for that side, `GET /api/v1/bookmarks/ID/SIDE/clip.sigmf-meta`, where `SIDE` is `A` or `B`. The added annotation carries the bookmark identifier and note. It uses the downloaded clip's sample clock, rounding outwards to cover the selection. Ordinary SigMF metadata does not include the bookmark.

## When the viewer is busy

Two requests draw or check a clip at a time. Others wait up to four seconds and then get `signal_busy`. Tiles do not wait for them. A request that is dropped stops its work.

The first use of a clip reads all of it to compare its digest. Later ones read and check only the seconds they need.

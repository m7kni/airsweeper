---
description: The files of a clip set, with raw clips, a stored spectrum and an index, and what the airsweeper viewer reads from them.
kind: reference
reader: integrator
---

# Clip sets

A clip set holds the useful parts of one recording: short raw clips, a spectrum of the whole recording, and the reasons why other items have no clip. This page describes the files that the viewer reads.

Set [`viewer.roots.clips`](../configuration.md) to the folder that holds the plans. The viewer's worker then lists the sets every five minutes and reads the new ones, the newest first. It needs an [edit connection](edits-and-backup.md), because it keeps what it finds in its own tables.

## Prepare media after a shared harvest

Run a separate media worker beside your [shared harvest](../shared-harvest.md). It waits for each accepted recording to be loaded into the search copy. Use a harvest node's settings and a private, writable clips folder mounted at the viewer's `viewer.roots.clips` folder. Keep the original recordings available to the worker or configure the node's usual input staging. Only use recordings whose full-band samples you may retain.

```sh
airsweeper-harvest-media node.json /mnt/clip-sets --recording-bytes 100000000 --bytes 1000000000 --watch 30
```

With `--watch`, one process picks up later loads as they arrive. Omit it to run one pass from your own scheduler. You can restart the worker on another node. Workers sharing the folder need a mount that supports shared `flock` and atomic directory rename. One media pass at a time can write that folder. Do not run other clip builders there at the same time. Give the viewer worker read access to the private output. It imports the sealed sets as usual and does not need access to the recordings.

The worker makes one spectrum per recording, even if there are no clips. It cuts around checked messages and calls. Because a raw clip holds the full band, it leaves out items in any time span with encrypted content or metadata-only retention. A cut never bridges a recorded gap. Longer items can have several pieces; the spectrum marks the gaps on the sample timeline.

The first byte cap covers a single new set. The second covers all sealed sets in the clips folder, including older attempts. Both include the spectrum, SQLite index and manifest. Allow extra working space for an unfinished set and the normal input staging. A set that does not fit stays queued; another smaller set can still fit. A restart skips sealed sets and rebuilds the unfinished recording without touching its source. A numbered folder without a manifest is reported as `partial` and left in place for inspection.

Read the aggregate JSON after each pass. `sets`, `clips` and `bytes` count newly sealed output. `skipped` counts items left without a cut in those sets, with counts by reason. `budget`, `unreadable` and `changed` count recordings to check again. For `unreadable`, check the source mount, sample identity and metadata; it does not mean the recording was quiet. Before using the output in place of an earlier builder, compare coverage and skip totals with that builder on a few saved recordings. Do not remove originals based on a media count.

## Build a set from a prepared survey

Run `airsweeper viewer build-clips DATA NAME RECORDING OUTPUT --first FIRST --samples SAMPLES` in the airsweeper environment. `NAME` is the recording basename without the SigMF suffix. `RECORDING` is its viewer recording ID. Choose one uninterrupted cut of at most one second and at most 1,048,576 samples. `OUTPUT` is the folder that holds the plans. The command publishes a sealed set without changing the original or replacing an earlier set for that recording. Run it only on recordings whose samples you are allowed to retain in this output. The worker still needs to link the recording in PostgreSQL before the viewer can use the set and apply its usual sample policy.

## Prepare clips for unknown signals

Let the viewer worker finish indexing the signals and any existing sets first. Use a local database and a private, writable `viewer.roots.clips` folder. Run one writer at a time. Only use recordings whose full-band samples you may keep there.

```sh
airsweeper viewer bulk-clips DATA --prefix PREFIX --config CONFIG --bytes 100000000
```

`DATA` is your local prepared survey folder, with `recordings` and `spectra`. `PREFIX` is the path to that folder as the search copy knows it, before `/recordings/`. `CONFIG` is the viewer configuration file. The command reads the database through the viewer's read connection. It does not run decoders, send samples away or change originals.

The batch uses the clear, unexplained signals on the Unknown page. A cut must cover the whole signal without gaps or silence and pass the viewer's [sample policy](signal.md) across its entire band. Several signals can share one cut. A known set takes precedence over the original, even when it does not cover every signal. Publishing a set also replaces direct access to other parts of that original in the viewer.

The byte limit applies to all files newly published in this run, including the spectrum, index and manifest. Allow extra working space for one recording and a temporary cut. The command checks the set before publishing it in one rename. A set that will not fit stays unpublished. Smaller sets can still fit. Repeat the command after an interruption or with a larger budget. It checks existing sets and leaves them alone. A stopped process can leave a private `.bulk-` folder, which the worker ignores.

### Check coverage before a retention decision

Read the JSON totals. A successful exit means the batch finished, not that every signal has a clip. Absent counters mean zero.

- `recordings` counts candidate recordings. Check that the expected recordings have been indexed. `sets`, `clips` and `bytes` count new output. `duplicates` counts repeated requests for the same cut.
- `budget`, `partial` and `unreadable_set` count recordings needing more space or inspection. A damaged final set is never overwritten. Check the mount, archive, spectrum and manifest before retrying.
- `existing` counts verified sets in the builder's folders. Wait for the worker to catalogue them, then repeat the command. `pending` counts signals awaiting that step. `covered` counts signals with a complete clip in the catalogue.
- `missing_original` means the original is absent, removed or outside the supplied mapping. `incomplete` means there is not enough coverage or timing information. Neither means the channel was quiet. Check the prefix and mount. Investigate `unreadable` or `stale` after a refresh. Do not bypass `encrypted` or `excluded`.

Check the [health totals](#files-that-go-or-change) and open the intended signals in the viewer to verify raw coverage. Keep the originals. These short cuts do not preserve the whole recording, and a batch report is not permission to remove anything.

## Folders

```text
<folder>/<plan>/<ordinal>/<attempt>/
  manifest.json                digests of all other files
  clips.db                     the index, a SQLite file
  clips/<key>.sigmf-data.zst   samples
  clips/<key>.sigmf-meta       SigMF sidecar
  spectrum/index.json          levels, scale and the place of each tile
  spectrum/tiles.bin           tiles
<folder>/removed.json          optional
```

- `plan` is the 64-digit name of a plan of a [shared harvest](../listen.md), and `ordinal` is the number of the recording in it, from 1. The viewer finds the recording by `recording_uid` in `clips.db`, or else by these two. `attempt` is the number of the harvest result that the set was made from.
- Names of plans and keys are 64 lower-case hexadecimal digits. Numbers have no leading zero.
- Write a set under another name, such as `3.partial`, with `manifest.json` last. Then rename the folder. A folder without a manifest is ignored.
- If a recording has several attempts with a manifest, the highest number counts. Its clips replace those of an earlier attempt.

## manifest.json

```json
{"files": {"clips.db": "<sha256>", "spectrum/index.json": "<sha256>"}}
```

It lists every file by its path in the set, with a SHA-256 digest in lower case. The viewer uses `clips.db`, `index.json` and `tiles.bin` only if their digests match.

## clips.db

The viewer reads these tables and columns. Others may exist. `source` means the original recording.

| Table | Columns |
| --- | --- |
| `info` | `key` and `value`, which is JSON. Needed: `plan`, `ordinal`, `attempt`, `source_start`, `source_centre_hz`, `source_rate_hz`, `source_samples`. Optional: `recording_uid` |
| `clip` | `key`, `centre_hz`, `flat_width_hz` (the usable width around the centre), `rate_hz`, `samples` (in the clip), `source_first` and `source_samples` (in the recording), `start_utc`, `scale`, `bytes`, `sha256`. Optional: `partly_silent` (0 or 1) |
| `clip_item` | `clip` and `protocol`. Used only in sets without `partly_silent` |
| `skipped` | `kind` (`call`, `message` or `observation`), `protocol`, `frequency_hz`, `reason`, `items` (how many). Optional: `code` |

Times are ISO 8601 with a time zone. A set can have no clips at all.

The viewer does not use the item keys in `clip_item`. A better decoder can give a transmission another key, so an item is matched by recording, frequency and samples.

### Reasons

`code` counts if the viewer knows it. Otherwise the text does.

| `code` | Text in `reason` | The viewer says |
| --- | --- | --- |
| `encrypted`, `encrypted-twin`, `encrypted-time`, `tetra-carrier`, `tetra-slot` | `encrypted`, `the same call was also read as encrypted`, `inside an encrypted call`, `carrier of a TETRA network that encrypts its traffic`, `TETRA slot in use for traffic`, or that text with more after it | `encrypted` |
| `format`, `band` | `format not wanted: NAME`, `digital TV band: spectrum only`, or a text that ends in `band`, `channel` or `channels`, or `Mode S`, or `Mode S and ADS-B` | `excluded` |
| `weak` | `under NUMBER dB over noise` | `too_weak` |
| `busy` | `busy channel: TEXT` | `sampled` |
| `outside`, or anything else | Anything else, or no reason | `other` |

Three more come from the set as a whole.

| The viewer says | Meaning |
| --- | --- |
| `waiting` | There is no set for the recording yet |
| `original_removed` | There is no set, and `removed.json` lists the recording |
| `unreadable` | There is a set, but it does not match its manifest or this page |

### Left out by frequency

The viewer offers no clip for anything on a frequency, or up to 6.25 kHz beside it, for which a set gives a reason that means `excluded`. The `kind` and `protocol` of that reason do not matter, and a wide clip of another signal does not count.

The reason `tetra-carrier` rules out what is not decoded on that frequency. The open control messages there have clips.

### Encrypted samples

The viewer works out which samples of a channel are encrypted, and offers no clip that holds one of them, wherever it is in the clip. A part stored as silence does not count.

- An encrypted call, or a message with a protected body, hides all samples from its start to its end. This includes the same signal read at another tuning, up to 6.25 kHz away.
- A clear call uncovers the samples it is on the air in, but only if it is a signal of its own: in the other DMR slot, or on another carrier. So a clip can hold both slots while the clear call lasts.
- A call that was read as clear and as encrypted is encrypted. That is a clear call at the same time as an encrypted one, between the same two parties, up to 12.5 kHz away.
- A set counts the items that it leaves out as encrypted, but does not name them. So a call of the same type on that frequency, or an item like the one asked for, counts as encrypted if no clip holds all of it and no encrypted sample is within 3 seconds of it. Nearer than that, the clip was cut because of those samples. A stretch of a recording that is no item counts as encrypted too if it overlaps such an item, or may be one itself.
- An item without a sample position uses its time.
- An item without a length hides as much as it could fill. A single DMR burst hides 60 ms. Any other DMR message hides 7.68 s, because a packet has a header and up to 127 blocks, 60 ms apart. For everything else nothing says when it ends, so it hides the rest of the recording.

Items that nothing marks as encrypted hide nothing.

## Clips

The samples are 16-bit little-endian I and Q in turn, one zstd frame for each second. The original value is the stored value divided by `scale`. Only the usable width is flat.

A frame holds at most 16,777,216 samples and says in its header how long it is. A clip has at most 65,536 frames.

The sidecar is standard SigMF. To list a set, the viewer reads one field of it, and only for clips marked `partly_silent`. In a set without that column, it does so for clips with an item of type `tetra`. `airsweeper:kept_samples` lists `[first, count]` pairs in samples of the clip. Everything outside them is stored as silence, so an item there has no clip.

To [draw or send a clip](signal.md), the viewer also reads `airsweeper:full_scale`, the largest original value that the receiver can give. Without it, levels have no fixed reference.

## Spectrum

`index.json` has `"version": 1`, `rate_hz`, `centre_hz`, `levels` and `tiles`. The spectrum covers the full rate of the recording, from its start.

- Each level has `bins`, `rows`, `bin_hz`, `row_seconds` and `planes` (`mean`, `peak`). The first level is the finest.
- Each tile is `[level, plane, row, column, offset, length, rows]`. `offset` and `length` are bytes in `tiles.bin`. More values may follow.
- `bin_hz` and `row_seconds` are at least 0.000000001, and `db_step` is above 0 and at most 10. There is at least one level. An index that claims more rows and columns than it has tiles for gives no picture.
- `tile` is the number of rows and columns of a full tile. A tile is zlib data with one byte for each value, row by row. The level in dB of full scale is `db_low` + `db_step` × value.
- `window` is the window of the transforms, `hann` if it is not there. `gaps` is optional and lists `[second, samples]` for each place where the recording lost samples. Write the sample count as a JSON integer. For compatibility with older sets, the viewer treats a floating-point length as a duration in seconds and converts it to the nearest sample at `rate_hz`.
- `tile_digests` is optional, but without it the viewer does not show the spectrum. It has the first 32 digits of the SHA-256 digest of each tile, as stored, in the order of `tiles`. A program that reads one tile can check it without the rest of the file.

## removed.json

An optional list of recordings whose original has been deleted, by plan.

```json
{"<plan>": [4, 17]}
```

If this file goes or has another layout, the viewer keeps the last list. To take a recording off, write a list without it.

## Files that go or change

The viewer looks at the files of each set once a day, and once an hour after a fault. It never deletes an entry because a file has gone. The entry then says `missing` or `changed`, and `available` again when the file is back.

A clip counts as changed if its size differs. If its time is later than that of the manifest, its bytes are compared with the digest too. Damage that changes neither size nor time is not seen here, so a program that reads a clip must check its digest.

`/api/v1/health` gives the totals under `clips`.

| Field | Meaning |
| --- | --- |
| `spectrums`, `clips` | How many are in the catalogue, with those that are missing |
| `sets_missing`, `sets_changed` | Sets whose folder has gone, or whose manifest was replaced by one that cannot be used |
| `sets_refused` | Sets that could not be read. They are tried again after ten minutes |
| `clips_missing`, `clips_changed`, `spectrums_damaged` | Single files, in sets that are there |

If the storage does not answer or its folder is empty, nothing changes. The state of the folder is under `files`.

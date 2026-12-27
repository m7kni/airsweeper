---
description: The files of a clip set, with raw clips, a stored spectrum and an index, and what the airsweeper viewer reads from them.
kind: reference
reader: integrator
---

# Clip sets

A clip set holds the useful parts of one recording: short raw clips, a spectrum of the whole recording, and the reasons why other items have no clip. This page describes the files that the viewer reads. airsweeper has no command that makes them.

Set [`viewer.roots.clips`](../configuration.md) to the folder that holds the plans. The viewer's worker then lists the sets every five minutes and reads the new ones, the newest first. It needs an [edit connection](edits-and-backup.md), because it keeps what it finds in its own tables.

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

An encrypted call and an excluded type never get a clip, also when a wide clip of another signal covers them. A set counts the items that it leaves out as encrypted, but does not name them. So another item of the same kind and type on that frequency gets a clip only if the clip holds all of it, with no part stored as silence.

## Clips

The samples are 16-bit little-endian I and Q in turn, one zstd frame for each second. The original value is the stored value divided by `scale`. Only the usable width is flat.

The sidecar is standard SigMF. The viewer reads one field of it, and only for clips marked `partly_silent`. In a set without that column, it does so for clips with an item of type `tetra`. `airsweeper:kept_samples` lists `[first, count]` pairs in samples of the clip. Everything outside them is stored as silence, so an item there has no clip.

## Spectrum

`index.json` has `"version": 1`, `rate_hz`, `centre_hz`, `levels` and `tiles`. The spectrum covers the full rate of the recording, from its start.

- Each level has `bins`, `rows`, `bin_hz`, `row_seconds` and `planes` (`mean`, `peak`). The first level is the finest.
- Each tile is `[level, plane, row, column, offset, length, rows]`. `offset` and `length` are bytes in `tiles.bin`. More values may follow.
- `tile_digests` is optional. It has the first 32 digits of the SHA-256 digest of each tile, as stored, in the order of `tiles`. A program that reads one tile can check it without the rest of the file.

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

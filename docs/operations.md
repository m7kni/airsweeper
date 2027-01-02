---
description: Disk space, analysing again, taking samples out, and what to do when something fails.
kind: guide
reader: operator
---

# Running it day to day

In Docker, put `docker compose run --rm airsweeper` in front of each command here instead of `airsweeper`. To write files to your computer, add a folder, as in `docker compose run --rm -v "$PWD/out:/out" --user "$(id -u)" airsweeper …`.

## What is in the data folder

| Path | Holds |
| --- | --- |
| `recordings/` | the samples, as SigMF, compressed with zstd |
| `spectra/` | the spectrum of each recording, for the page |
| `catalogue.db` | the results, in SQLite |
| `config.toml` | your settings |

To back up the results alone, copy `catalogue.db` and `config.toml` while airsweeper is stopped.

Keep a backup before upgrading if you may need to go back. Requests to the web page
can read a version 3 catalogue without changing it. The first writable open, including
`airsweeper web` at startup, upgrades it to version 4 by adding an index without changing
any rows. Versions that support only schema version 3 or earlier refuse to open the
upgraded catalogue for writing. Use the backup if you need to run an older writer.

## Analyse again

After an update, ask for old recordings to be analysed with the new detectors:

```sh
airsweeper reanalyse --low 430 --high 440     # only these frequencies, in MHz
airsweeper reanalyse --type lora              # only recordings where this was heard
airsweeper reanalyse --names                  # only decide on names again; takes seconds
```

The page says how each signal was found and what its name rests on. For results from an older version, `--names` fills in the second; the first needs the whole analysis again.

Without `--names`, this queues matching finished or failed recordings that still have samples. If no analyser is running, start `airsweeper analyse --once`. The `--names` option works immediately across the whole catalogue and ignores the filters.
Signals and unknown groups are rebuilt at startup, when analysis becomes idle and at intervals while it is busy. New results can take a short time to appear on the page after a recording is analysed.

## Take a signal out

```sh
airsweeper cut --low 433.8 --high 434.0 --out /out
```

This writes that piece of spectrum from every recording that covers it, as SigMF, for use in programs such as inspectrum or GNU Radio. The page of a signal has a button for the same thing. The file also lists the signals found there, with how each was found and named.

## Join a long recording

```sh
airsweeper join /data/recordings --out /out
```

A pass with `seconds` above 60 is saved as 60-second files. Most radios keep running between them, so the files fit together without a missing sample, and `listen` [reads on from one file to the next](listen.md#what-it-reads). Other programs read one file at a time and cut a message at the join in two. For them, `join` writes each unbroken series as one SigMF pair and leaves the originals alone. Give it a folder, or the `.sigmf-meta` files you want. For `record-duo`, give all its pair folders. It needs as much free space as the samples take uncompressed: about 2.4 GB for a minute at 10 MS/s.

`join` only accepts files that the recorder linked. Recordings from before this version, or from an SDRplay or RTL-SDR with antenna power on, have a short gap between files and stay separate.

## Is a slice really quiet?

```sh
airsweeper quiet --low 430 --high 440
```

This averages all recordings of each slice and says what they hold. Where nothing was found, it gives the levels above which it would have been: "nothing found above these levels". It never says "empty", and you should not use it to choose recordings to delete. Averaging helps with steady signals only. A short burst under the level given, or one that came while nobody was recording, leaves no trace. The page of a recording says the same about its slice. The levels are in dB over the noise in the width given, and hold for places without a stronger signal.

The command also lists signals that were perhaps made in the receiver or by electronics close to it. They lie at the same distance from the tuned centre in several slices, or at multiples of one frequency. The list on the page marks them, and "Show: Perhaps made in or near the receiver" lists only them. This needs at least four slices from one radio and is a strong hint, not proof: a signal that happens to lie at such a place is marked too. A signal whose type was measured or decoded is never marked, unless that type is itself interference, such as a bare carrier.

## Import recordings

```sh
airsweeper import /path/to/folder
airsweeper analyse --once
airsweeper quiet
```

Import copies the pairs and queues them. Use a folder of pairs or give it one `.sigmf-meta` file to import a single recording. Run analysis against the same data folder. In a fresh catalogue, `quiet` should show a slice for the analysed input. A zero exit from `analyse --once` alone only means the queue has stopped.

Use one SigMF channel and tuning, with at least 0.1 seconds of samples beside the metadata. Rates from 1 kS/s to 1 GS/s and formats `ci8`, `cu8`, `ci16_le`, `ci16_be`, `ci32_le`, `cf32_le` and `cf32_be` are accepted. For plain pairs, import can also centre `cu16_le` on zero and supply a zero Q component for real `ri16_le` or `rf32_le` samples. These conversions keep the original pair. Import keeps recognised fields such as gain, scale and gaps. It omits the author and position.

Metadata documents may be at most 16777216 bytes. Archives and converted inputs need temporary space as well as space for the imported recording. If import reports insufficient temporary space, free space on the temporary filesystem and retry. Import rejects incomplete archive datasets and incomplete inputs that require conversion.

## Exchange recordings

```sh
airsweeper export first --out /out/first.sigmf
airsweeper export first --include second --out /other/both.sigmf-collection
airsweeper import /other/both.sigmf-collection
```

Use the recording name without its suffix. A `.sigmf` file is an uncompressed tar of one pair. A collection needs the plain pairs beside it. Send the whole folder if sharing is permitted. Raw samples can contain private data. Use fresh names on a filesystem that supports hard links. Export includes the current analysis annotations. Import checks the collection's metadata hashes and each supplied dataset hash. It copies the samples, not the analysis results. Imports of bundles, archives, checksummed pairs and recordings with hardware readbacks are copy only. The move option remains available for ordinary unmarked plain pairs. It needs room for a full copy. It checks the copy before removing the source and forces lossless storage even when `storage.lossless` is off. Import still drops unknown fields and annotations for privacy. These paths have been tested with synthetic recordings.

Use `airsweeper export first --out /out/first.analysis.json` to save just the current SigMF metadata and analysis annotations. Choose a fresh output name to refresh them. Keep this companion with the exact dataset it describes. It is not another recording. Where the analysis identifies a standard or modulation, the annotation gives those details, not the emitter. A recording without a supplied calibration omits the capture details rather than guessing them. Synthetic captures use unit scale, zero attenuation and no antenna.

For a smaller private copy of `ci16_le` samples, use `airsweeper export first --out /out/first.iqz`.
This groups equal bit positions before compressing each second separately. Synthetic 12 and 14 bit samples took less space than plain Zstd. Other inputs may not. The original stays in place. This is an airsweeper format, not a SigMF archive. Run `airsweeper import /out/first.iqz` to recover the plain pair and check its sample hash. Allow space for the temporary uncompressed copy as well as the imported recording.

To copy only observed signals after analysis, run `airsweeper export first --clips --out /out/clips/signals.sigmf-collection`. Each clip includes extra bandwidth and up to 125 ms before and after the observation. Overlapping windows for the same observation share a clip. An observation with no times keeps the whole duration. Unknown signals are included. Point `listen` at the clip folder, not at the manifest. The command keeps the original and does not change automatic removal settings. The clips may take more space than the original on a busy band. Replay was checked with synthetic AX.25 packets.

`airsweeper cut` uses stored sample offsets. Its output start time includes known sample losses at or before the cut, and gaps inside the cut remain marked at the output rate. These timings were checked with synthetic recordings.

## Manage wideband copies

`retain` is an offline command for a separate cache of wideband IQZ copies. It never removes an original recording, an ordinary export, a spectrum, a clip or catalogue results. Stop recording and analysis before running it. It needs a finished analysis and `ci16_le` samples. The original must remain available. Keep the older `storage.delete_oldest` setting off. That setting and the separate `remove` command do not consult these pins.

```toml
[retention]
enabled = true
budget_mb = 5000
ttl_hours = 72
pass_hours = [["quick", 24]]
pin = ["first"]
auto_pin = ["unknown", "decoded", "rare"]
```

```sh
airsweeper retain --cache first --dry-run
airsweeper retain --cache first --apply
airsweeper retain --dry-run
airsweeper retain --apply
```

The first two commands preview and then add a managed copy. The next two check all managed copies, then replace eligible ones with clip collections. The example pins `first`, so it stays wide. Expiry runs before the oldest remaining unpinned copies give way to meet the budget. Pins win over both limits. A recording without observations stays wide. The budget excludes originals and permanent clips. Allow room for the clips alongside the copy. They can be larger than the copy.

Each managed folder under `derived-iq/` belongs to one UTC date and catalogue row. Leave the receipt and original in place. If an interruption leaves both clips and the wide copy, the command refuses to replace them. Check the files before making further changes. Synthetic tests replayed a checked packet from a clip without the parent.

For `cf32_le`, full scale defaults to 1. Import and the sweep check the complex
sample magnitude after applying `airsweeper:scale` and `airsweeper:full_scale`.
A different scale can make one burst look like several carriers. To allow short
peaks, airsweeper refuses a recording if at least 32 samples in a block of 256
exceed four times full scale. Blocks start at the first sample and include any
short final block. It also refuses non-finite samples.

Import checks before copying or moving the recording. The sweep stops on a bad
recording rather than reporting silence. Neither changes the samples to make
them fit. Check the exporting program's scale and correct the metadata on a copy
before trying again. Integer recordings keep their declared scales.

## Check local radios and recordings

After `just setup`, run `just hil-check CONFIG` with a private configuration file.
The check opens each configured idle radio and compares its advertised rates with
the requested rate. It does not tune or record. A busy radio fails the check.
Give each receiver an unambiguous selection.

For a local regression check, run `just corpus-check MANIFEST`. The manifest is
a private UTF-8 text file. Put one expected signal type, a tab and the path to
its SigMF metadata on each line. Relative paths start at the manifest folder.
Keep both the recordings and the list outside the checkout. The check runs the
detectors again without changing the saved results. A missing type, unreadable
recording or reader error fails that row.

Both commands print only pass and failure counts. A failure or an empty list
returns a non-zero exit status. Neither command runs as part of `just check`.

### Compare reader counts on saved cuts

Use `python -m airsweeper.corpus` to spot count changes that a signal type
check cannot see. Use short, authorised SigMF recordings. Keep the recordings
and the manifest outside the checkout. Recording paths are relative to the
supplied folder. Both the SigMF metadata and its samples must stay inside it.

For example, an invented packet recording could have this JSON manifest:

```json
{
  "version": 1,
  "items": [
    {
      "recording": "invented.sigmf-meta",
      "reader": "packet-dmr",
      "hz": 444022000,
      "width_hz": 15000,
      "expected": {"frames_passing": 3, "checked_messages": 3},
      "tolerance": {"frames_passing": 1}
    }
  ]
}
```

Use a [harvest reader name](#reader-selection) with its channel centre and
width. For a standalone listen mode, set `"engine": "listen"`, use the mode as
the reader name and omit `width_hz`. `tetra-bsch` uses listen by default.
`mode-s` uses the wide survey by default and takes neither channel setting.

Compare only the metrics listed in `expected`. `frames_passing` counts retained
messages that passed a check, or the decoded survey frame counts for Mode S.
`window_frames` sums the frame counts in found harvest windows.
`checked_messages` counts retained messages with either check verdict.
`without_check` counts other known message and observation rows, including
messages with a failed check. `calls` counts retained call rows and
`call_seconds` is their total length rounded to a tenth of a second. If
bringing over counts that allowed 0.3 seconds or 5%, whichever was larger,
write that absolute allowance in `tolerance.call_seconds`.

```sh
python -m airsweeper.corpus check "$recordings" "$manifest" --jobs 4 --reader packet-dmr
```

A missing tolerance means exact agreement. A difference beyond the allowance
in either direction fails, as does a missing input, uncovered channel or
reader error. A filter that selects no items also fails. Item numbers start at
one and stay the same when filtered. The report shows actual and expected
numbers, never reader output or private fields. Readers may create private
data in temporary storage during the check. The command disables telemetry
and does not load a DMR access-word file.

To check in the published image, mount both inputs read-only and provide an
offline scratch area. Use the image you want to compare:

```sh
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
  --mount "type=bind,src=$recordings,dst=/recordings,readonly" \
  --mount "type=bind,src=$manifest,dst=/manifest.json,readonly" \
  --entrypoint tini ghcr.io/m7kni/airsweeper:main -- \
  python -m airsweeper.corpus check /recordings /manifest.json --jobs 4
```

Checking never changes the manifest. After reviewing an intentional change,
replace the selected baseline in a separate step:

```sh
python -m airsweeper.corpus update "$recordings" "$manifest" 1 --reason 'Intentional reader change'
```

This rereads that item, preserves the tolerance and writes the old and new
counts and the reason into the private manifest. It does not change a failed
or missing item. The manifest must be in a writable folder so it can be
replaced atomically. Keep the reason out of shared reports too.

### Keep a private golden IQ corpus

Use `just reference-iq MANIFEST` to run registered detectors, `listen` readers and
`harvest` packet or voice readers against short private channel slices. Keep the
TOML manifest, slices and cache outside the checkout. The command rejects a
manifest or slice path inside the checkout and prints only reader names, counts
and a final checked, passed and failed summary. Decoded text, identities,
positions, coordinates and raw payload hex are never printed.

Existing `merbanan/rtl_433_tests` rows keep their `url`, `sha256`, `licence`,
`reader`, `rate` and `expected` keys. A local row uses `path` relative to the
manifest folder or an absolute path outside the checkout, and the sample file's `sha256`:

```toml
[[sample]]
path = "slices/invented.sigmf-meta"
sha256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
licence = "Invented example"
reader = "telemetry-crc8"
engine = "listen"
expected_types = ["telemetry-crc8"]
min_checked = 1
min_measured = 1
certainty = "decoded"
fields = ["frame_hex", "sequence"]
calls = true
audio = true
```

`reader` names a registered detector, a `listen --mode` reader or a harvest
reader. Set `engine` to `detector`, `listen` or `harvest` when a name is shared.
`width_hz` is required for harvest rows; `hz` defaults to the slice centre.
`expected_types`, `min_checked`, `min_measured`, `certainty`, `fields`, `calls`
and `audio` are optional aggregate invariants, and at least one is required.
`path` may name `.sigmf-meta`, `.sigmf-data`, `.sigmf-data.zst` or a `.cu8`
file with the legacy `expected` count and a `listen_sensors` reader.

Extract compact channelised slices with `just reference-iq-extract`:

```sh
just reference-iq-extract recording.sigmf-meta private-slices \
  --frequency 433916000 --offset 0 --duration 0.3 --bandwidth 150000 \
  --reader telemetry-crc8 --name invented-slice \
  --strip-metadata --manifest private.toml
```

The extractor writes `NAME.sigmf-meta` and `NAME.sigmf-data.zst` (one-second
zstd frames) and adds a manifest row with the sample SHA-256 and baseline
aggregate counts. `--strip-metadata` clears the receiver label, capture start,
calibration and source annotations. It also accepts a JSON export with an
`items` list, each item holding `recording` relative to the export, `frequency_hz`,
`sample_offset`, `duration_s`, `bandwidth_hz` and optional `reader`, `engine`,
`name` and `width_hz`. Without `--manifest`, the extractor prints the matching
TOML row instead. Never commit private slices or manifests.

## Check known channels

Use `airsweeper harvest` when you already know which detectors to try at which
frequencies. Supply SigMF metadata files or folders in priority order. The example
below uses an invented centre frequency and a channel width in Hz.

```sh
airsweeper harvest --data results --channel 200031000:15000:pocsag captures
```

Repeat the channel option to share a recording pass. Use channel detector names,
not signal types. Only complete passbands inside the recording's usable width run.
Plain files and zstd streams are read in place. Rates must be whole kS/s up to
50 MS/s. The worker shares the FFT across readers and reads the input again
for each extra pass. The target is 16 MS/s of output per pass. A wider
channel runs alone. Outputs up to 50 kS/s stay together to preserve the
reader windows. If that group or a single channel exceeds the hard limit
of 64 MS/s, narrow the selection or width. Give each
frequency and decoder a single width. Use a new private output folder
(mode 0700) for the shared listen and harvest database.

Each worker has 25 minutes to complete a window or observer block and an hour
from submission to return a recording. Set `--worker-timeout SECONDS` to
change the total time for unusually long captures. A missed deadline stops
only that worker and fails the run after the others finish.
Workers also have 15 seconds to exit after
the last result. Repeat the command with the same output folder to retry
unfinished recordings. The writer keeps already committed results.
For DMR voice decoder timeouts, see [what listen saves](listen.md#what-it-saves).

Recordings that need several passes use checkpoints automatically. Retry with
the same input and settings on the same worker storage. The worker restores
finished passes without reading their samples again. Allow space for private
results until the recording commits.

For a single pass, add `--checkpoint` to keep completed voice batches, including PCM for calls
in progress, and independent packet batches under `.unfinished` in the
private output directory. A restart reads the input again, rebuilds the
channel bank and stateful histories, and reuses matching batches. An
unindexed compressed source can require a full prefix read. The writer
removes the restart files after committing the recording. Keep this
directory private, including during an interruption.

The parent writes counts, active slots, idle times and the most recent
error class to `progress.json`. The optional Linux service wrapper
`airsweeper.harvest.service.control` takes an output folder, a unique user
unit name, an action, the launch command and its settings. Use `start`
once and `status` to inspect progress. Use `pause` to freeze the whole
control group, including input copies. Frozen time does not count towards
worker deadlines. Use `stop` to release workers or `resume` to thaw or
restart. Restore the original settings and reader code before resuming
after a change. The wrapper records their digest in `launch.json` and
refuses to mix builds.

Start each survey with an empty data folder. The harvest checks the
database format and requested reader builds before recording a run.
An older database or a different build of the same reader requires
a fresh output folder. Repeating the command cannot override this check.
Use `backfill` to upgrade selected windows in a compatible interval index.
A partial upgrade can leave other windows on the old build. Keep those
generations separate when exporting a complete survey.

The `harvest` view in `results/harvest.db` has a row per recording, passband,
detector and minute from the start of the recording. The strongest reported type
and its certainty describe the evidence. Narrow detectors read a minute at
a time. If narrow channels together exceed 1 MS/s the bank uses overlapping
four-second windows for them too. Faster channels use overlapping four-second windows through 250 kS/s
and two seconds above that. Their summary
keeps the largest count from any one window for that type. A zero can mean
the detector supplies no count. Frames spanning a minute boundary or longer
than the overlap can be missed. The default keeps summaries only.

### Reader selection

The command requires an explicit channel plan. It runs the requested
readers on covered windows, subject to service restrictions, amateur
admission and the optional signal gate. It adds no
readers by default. A frequency alone cannot distinguish a voice call,
a control channel and a packet burst. Repeat `--channel` to request all
applicable readers in the same pass. A voice reader alone can miss data.

Use `--retain` for `observe`, any `listen-` reader or `--from-cache`.
Channels for `packet-pocsag`, `packet-flex`, `packet-dmr`, `packet-dcs` and
long amateur slots must be at most 25 kHz wide.

These are examples for `--channel`, not the names you pass to `listen --mode`. See [what listen reads](listen.md#what-it-reads) for the mode list and how to interpret test evidence. A reader being available does not mean its external decoder is installed.

| Input | Readers to request |
| --- | --- |
| Unclassified | `observe` for measurements and interval offsets |
| Analogue speech | Prefix `listen-` to `am`, `airband-am`, `military-am`, `nfm`, `marine-fm`, `amateur-fm`, `repeater-fm`, `business-fm`, `short-fm`, `usb` or `lsb` |
| Digital speech | Prefix `listen-` to `auto`, `dmr`, `dpmr`, `nxdn48`, `nxdn96`, `p25-1`, `p25-2`, `ysf`, `dstar`, `m17` or `x2-tdma` |
| Digital signalling | `packet-dmr` for DMR data and counts. For the remaining signalling modes use the list below. |
| Paging, squelch and packet radio | `packet-pocsag`, `packet-flex`, `packet-pocsag-512-batch`, `packet-dcs`, `packet-ax25`, `packet-il2p`, `packet-fx25`, `listen-aprs` |
| Narrow data | `mpt`, `telemetry-4fsk`, `packet-v23-kermit` |
| Short-range and telemetry | Prefix `packet-` to `fhss-23000`, `e9ca`, `si443x`, `paired-fsk`, `paired-2400`, `cc-50000`, `cc-76800`, `telemetry-crc8`, `fsk-24100`, `fsk-9600-crc8`, `manchester-15625-crc10`, `manchester-16000-crc8`, `manchester-7812`, `toyota-tpms`, `ffsk-3b28`, `sensor-rtl433`, `tyre-rtl433` or `eurochron` |
| Metering and home devices | Prefix `packet-` to `mbus-2400`, `mbus-n-b`, `wmbus`, `wize-ld1200`, `knx-rf`, `enocean`, `zigbee-subghz`, `zwave`, `ramses2` or `x3d` |
| Chirps and mesh | `packet-lora`, `packet-lorawan`, `packet-meshtastic`, `packet-meshcore` |
| QAM packet radio | `packet-qam-10000` |
| Pulse measurements | `packet-repeated-ppm`, `packet-fsk-30000`, `packet-fsk-2504`, `packet-polled-20000`, `packet-pulse-12` |
| Navigation measurements | `packet-dme` needs at least 2 MS/s. Use `packet-nav-ident` for identifiers. |

Use the canonical names `ysf`, `p25-1`, `p25-2` and `x2-tdma` for
the listen aliases `fusion`, `p25`, `p25p2` and `x2`. These are the same
readers. The harvest excludes broadcast FM audio by design. Use
`broadcast-fm` for metadata and declare known protected services below.

Use `packet-navtex` on a narrow channel centred on 490 or 518 kHz. The reader
looks ahead across a cut to finish a checked bulletin but dates it by its
heading. Without `--retain`, harvest counts bulletins without storing their
text, station, subject or serial.

Use `packet-mains-energy` for myenergi at a channel sample rate of at least
200 kS/s. The reader uses the full recording to decide whether it can report
a frame as checked. Use `--retain` to keep the [checked frames and documented
fields](#private-output-and-replay) in private results. Without it, harvest
keeps summaries only.

Use `dvbt2-l1` on a centred DVB-T2 multiplex with its full passband. It checks
P1 and L1-pre before reporting transmission parameters. Physical layer pipe
parameters also require a separate L1-post check. Like `dvbt-tps`, it saves
signalling observations only. It does not read programmes or retain IQ, even
if an overlapping `observe` reader was requested.

### Amateur slots and pictures

With the amateur listen family installed, prefix its mode with `listen-`.
For example, use `--retain --channel 145662500:15000:listen-cw-fm`. The
default reason is `band-plan`. It selects only listed mode and frequency
pairs. You can add a fourth field to the channel option for amateur modes.
For example, `144144000:15000:listen-psk63:rsid` means an independent
Reed-Solomon identifier has already identified PSK63 on that channel.

Use `detector` only for an independent detection of that mode on the
requested channel, or `checked-frame` for a previous checked message in
a checked mode. These are assertions from the channel planner. Use
`manual` for a targeted trial inside a supported amateur band. A
band-plan entry alone does not suffice for fldigi text: `manual`,
`detector` or `rsid` can enable it. The native Morse reader looks for
keying first. RTTY and PSK31 require their own framing or phase evidence.

The work settings and accepted events include `admission_reason`.
The `amateur_rejections` table records counts by channel, reader, minute,
source, reason and refusal. A rejected interval has state `rejected`.
An `empty` interval ran the reader without a result. A rejected attempt
cannot erase an earlier accepted message.

Use the USB dial frequency for WSJT-X modes. A channel of up to 25 kHz
can read complete UTC slots across decoder boundaries. SSTV takes up to
296 seconds of following samples to finish a picture whose header starts
in the window. Each job releases the extra samples after processing them.
Replay uses only contiguous intervals of the same capture. A missing
interval can truncate a slot or picture.

The reader receives its registered sample rate. Allow at least 48 and
96 kHz for 19,200 and 38,400 baud packet channels respectively. DVB-S
needs at least 1.35 times the symbol rate in usable bandwidth. Use the
available 8 MHz for 625-line television. These wide channels use short
windows. JS8 uses the UTC period of its selected speed.

Packet radio and ARDOP readers timestamp frame ends. The 300 baud
reader can inspect the previous 70 seconds, other packet rates and
ARDOP the previous 20 seconds. Each gets one more second for decoder
output. Only the interval containing the end owns the result. Replay
stops at gaps and leaves adjacent results in place.

For LoRa and Sigfox packets, pulse-width trains and FFSK bursts, the interval
containing the onset owns the result.
The reader can use samples from later cuts to finish one. A saved-cut
replay uses adjacent cuts as context without replacing their results. A gap
can leave a packet incomplete.

Old plans can still request `widechirp`. The request finishes as `done` with
no results. The sweep reports a checked threefold LoRa chirp as a receiver
image. Its `measured_frequency_hz` is the frequency of the copy.

Explicit and automatic voice readers decode once per minute with one second
of context on either side when available. Busy banks share this read across
their four-second intervals. Above 128 MiB of pending channel samples the
worker uses unlinked temporary files in its staging directory.
Each interval contributes only the PCM
samples inside it. Adjacent audio with the same channel, format, slot and
call identity stays open until silence or the end of the input. The writer
encodes one MP3 and records the first sample. A continuous carrier splits
every 30 minutes and `previous_part_sample` links each part to its predecessor.
If the worker stops mid-call, a fresh claim replays the unfinished recording.
Backfill follows calls that start in the selected interval until silence,
a gap, the part limit or the end of the recording. It leaves other starts
outside that interval alone. A shorter retry cannot truncate a stored
call at the same start. A failed final encode affects only its reader.
An encrypted call keeps its metadata without audio. A missing encryption
flag does not suppress audio or trigger a second pass. The interval
index lets you replay from the original. The harvest withholds new sample
caches on overlapping channels during the affected minutes. Use
`backfill --read-from original` to revisit an indexed window from its parent.

An unverified result is an observation. A picture from SSTV, Feld Hell,
analogue television or a checked digital television message is listed under `decoded.file` and `decoded.sha256`. A table check does not verify video.
The PPM file lives in the private audio folder. It is published after the same passband
checks as a call.

### Private output and replay

Use `--retain` only for recordings you have permission to decode and keep.
The offline database can contain checked messages, readings, positions
and references to MP3 files under `audio/`. The default with `--retain`
keeps an interval index for replay and writes no IQ. Never publish the folder.
A detector which only supplies a count cannot recover the original fields.
Its evidence describes a window. The dedicated `mpt` and `telemetry-4fsk`
readers give checked frames. Use `listen-auto` for digital calls or specify a
listen mode such as `listen-dmr` or `listen-aprs`. These readers use the same
tuning and store on every band. Voice needs the external tools described
under listen. Encrypted calls yield no audio.

With the corresponding listen modules installed, use `listen-fusion-data`,
`listen-tetra-bsch`, `listen-dstar-data`, `listen-m17-data`, `listen-p25-data`,
`listen-smartnet`, `listen-edacs`, `listen-dpmr-data` or `listen-nxdn-data`
to check signalling on the same channel as voice. The signalling reader
uses the shared 48 kS/s input and can return messages and positions without
starting the audio encoder. Include the voice reader separately for calls.

After a valid checksum, `packet-e9ca` names a matching long header
Homematic IP. Older eQ-3 systems may share it. The reader marks the body
with `body_encrypted`, leaves the bytes and wire checksum out of the result,
and does not read the body. It names a six-byte reply only
when the same address pair appeared in such a frame in the previous
100 ms of this read. It reports neither the addresses nor the counter
as separate fields. The hopping reader estimates the centre from the
alternating preamble, even when one tone dominates the payload.
Both packet readers have been tested on real and synthetic recordings.

The Manchester reader accepts 6, 14 or 17 octets followed by CRC-8. It
retains no message content. The telemetry reader can tune to either tone
when both fit in the channel. It rejects an inverted starting carrier.
The repeated PPM reader counts a continuous pulse train once across a
one-second boundary. A quiet gap separates nearby transmissions.

For `packet-paired-2400` a valid sum and plausible temperatures suggest
a room thermostat. The measurements are room temperature, setback and
active setpoint in °C.

For myenergi, `packet-mains-energy` with `--retain` keeps every frame with a
valid CRC-16 at lengths 30 through 61 bytes. The length counts the payload
bytes. `decoded.frame_hex` keeps the length byte and payload as received,
without the preamble, sync word or CRC. Keep these bytes private.

The reader undoes the published counting XOR mask (`byte ^ (0x7F - index)`).
It decodes the shared Eddi, Zappi, Harvi and Libbi records into plausible
readings and device serial parties: Eddi frequency, voltage, diverted energy,
divert power and current; Zappi charging power, session energy, PWM, mode
code and CT subrecords; Harvi serials and CT power/current; Libbi serial and
battery state of charge. A 61-byte historical frame can report up to three
plausible voltages, frequency and, with a 0x5A5A type, its serial. Unknown
lengths and types keep only the checked frame, length and type label.
Out-of-range values are omitted. The new field mappings were tested on
synthetic recordings only, without received material.

Use `packet-slotted-fsk` on a 22 kHz channel for portable traffic lights.
A checked reply gives the light's position from 1 to 8 within its set,
its mode and, when known, its colour and elapsed seconds in that colour.
It also keeps `frame_hex`, `site_id`, `flags` and `data_9_11` for any
checksum-verified controller frame, not only the common type bytes. The reader
checks each burst separately. A weak burst may yield only a slot measurement,
which keeps its 156 demodulated bits in `frame_hex`. Neither keeps unit numbers.

Three FSK readers can keep private partial messages without a full check. Use
`packet-slotted-fsk` for repeated slots, `packet-countdown-fsk` for a descending
four-bit count and `packet-repeated-block-fsk` for repeated six-byte blocks.
Choose a channel width of 22, 180 and 49 kHz respectively. They report no
identity or physical reading. A missing interval means the reader could not
confirm the next packet in the expected window.

For countdown packets, `crc_high_passed` compares the last octet with the
high byte of CRC-16/IBM-3740 over the 13 octets after sync. Count true
and false values separately. Either result keeps the row measured.
These readers have been exercised on real and synthetic recordings.

The repeated block reader names a weekly heating programmer when all
seven days contain three valid on/off pairs in time order, or when at most
92 of the 336 programme bits differ from a published factory setting.
For a valid programme it keeps the parsed seven-day, three-period schedule
and the header fields (`sync`, `length`, `header` and `preamble_errors`) in
`decoded`, and keeps the result measured. It reports no maker. Real and
synthetic recordings tested the factory setting. Synthetic recordings
also tested other valid programmes.

For partial messages the slotted reader learns forms within a cut. Slots
start at zero and do not identify light positions. Only the
first slot of the short schedule has two states. They are labels for a bit
pattern. Confidence is the fraction of bits matching the nearest form, the
fraction of alternating training bits in the countdown packet, or the
normalised correlation with the repeated block packet's opening symbols.
These scores describe fit. They cannot give the probability of a correct message.
The length is a candidate even if individual hard decisions disagree.
The slotted, countdown and repeated block readers keep raw decisions, with
one for the high tone, packed most significant bit first. Use `frame_bits` to
discard final padding.

Two more partial readers need an explicit channel. Choose
`packet-short-sync-fsk` with a 100 kHz width for the short two-tone burst.
The raw decisions start at the first alternating chip after the carrier.
Its score is the fit to the alternating lead and sync word.
Use `packet-paired-mark-ook` with a 20 kHz width for the keyed train.
It keeps the last unpaired mark and scores how closely the edges fit the
clock. Neither reader assigns meaning to the bits.

For short-range packets choose `packet-` followed by a mode from an installed
reader's `MODES`, for example `packet-cc-50000` or `packet-wmbus`.
`packet-fsk-30000` gives a checked message when the CRC-8/MAXIM-DOW check
passes, with `frame_hex` and protected `payload_hex`; framing without that
check remains an observation. `packet-manchester-7812` keeps checked
`frame_hex` and `payload_hex`. `packet-repeated-ppm`, `packet-fsk-2504`,
`packet-polled-20000` and `packet-pulse-12` keep corroborated repeated
codewords as partial messages, with `frame_hex` in `decoded` and the reason in
`partial_decode`. `packet-pulse-12` gives one row for each corroborated code at
the time the transmitter is on the air, with the measured length. A carrier
that runs on for more than six seconds after its interval is measured up to
there, and its row says `complete: false`.
`packet-ffsk-3b28` reports a checked message when every block and the packet
CRC pass. Otherwise the burst remains an observation with its duration and
no packet bytes. Use `mpt` for checked MPT 1327 codewords.
`packet-qam-10000` gives a checked message where the code of a burst passes
or where an uncoded 16QAM or 64QAM CRC-16/X-25 check passes, and an observation
where it does not. Checked bursts keep `frame_hex`. When `observe` runs in the
same pass, both take the place of the unknown burst on that channel. Run the
reader on its own to keep the unknown rows beside the measurements. A
LoRa header check covers the physical header alone.

Use `observe` where the reader is unknown. For offline access without
the original, request a cache by reader name or detected type. Repeat
`--cache-type` for more choices. Supply a positive `--cache-mb` limit
for all published pairs in this data folder, in decimal MB. Each worker
may also stage one temporary pair. Windows beyond the limit keep their
index entries and remain eligible for backfill from a recording or slice.
To cache observer windows and later try a pager reader on them, run

```sh
airsweeper harvest --data results --retain --gate --cache-type observe --cache-mb 50 --channel 200031000:15000:observe capture.sigmf-meta
airsweeper harvest --data results --retain --from-cache --channel 200031000:15000:pocsag capture.sigmf-meta
```

Use `packet-pocsag`, `packet-flex` and `packet-dmr` when the checked packet
readers are installed. They report separate counts in `packet_checks`.
For paging these are BCH words, for DMR they are CRC checks on data.

A zero pair means the reader ran and found nothing to check. A missing
row means counts are unavailable, not that every check passed. Keep both
counts nullable when joining the table. Count attempts before discarding
unreadable data, whether or not messages are retained. Do not add counts
from different readers as if they had the same unit.

The 512 baud batch reader counts exact and non-exact words in accepted
batches. The tower reader counts complete sync peaks, even if two checks
agree on one peak. AX.25 counts complete addressable frames and FX.25
counts tagged words. IL2P counts a complete end-to-end check once per
opening, not once per timing or attempted correction.

The RS41, DFM, M10 and M20 adapters receive reports from `rs41mod`,
`dfm09mod`, `m10mod` and `m20mod` respectively. Those reports do not
distinguish silence from rejected input, so check totals are unavailable.
The same applies to reports from `rtl_433`. Checked reports keep clear
`frame_hex` when the upstream JSON or raw output supplies the frame bytes;
rtl_433 frames use its `codes` hex, and the paging, DGPS, sensor and
Inmarsat-C readers keep their verified bytes for replay. A missing program
or a reader error still fails the job. Analogue homing has no packet check.

Read `frames` for recovered messages and filter `from_cache` to zero for
the original capture or one for replay. A reader can supply an address or frame time. Otherwise pages share the
receiver window time. The event key uses stable page fields and an
ordinal for identical events at the same sample. The
`pocsag` and `flex` detectors have different acceptance rules.

Short E9CA and hopping FSK packets use 100 kS/s, and telemetry with
CRC-8 uses 150 kS/s. E9CA finds individual transmissions. The other two
readers step forward one second at a time with 200 ms of overlap.
Repeated checks on the same bytes less than a millisecond apart count once.

For `packet-sensor-rtl433`, matching checked reports at the same sample with the
same decoded fields are counted once across neighbouring overlapping cuts of
the same request. Reports without decoded fields cannot be matched this way.

The analogue modes use the listen reader at 48 kS/s. A recording of
analogue audio is a measurement. It does not prove a digital protocol.
When the selected readers identify broadcast FM, DAB or a public mobile signal,
the harvest keeps metadata alone and skips audio and IQ retention on that
passband. Other tunings in the same recording remain eligible. Unknown bursts
still need an explicit tuning or an `observe` request.

A prior scan can mark a passband with `metadata-wfm`, `metadata-rds`,
`metadata-dab`, `metadata-gsm`, `metadata-umts`, `metadata-lte` or
`metadata-nr`. A declaration is not proof of a broadcast. With retention on,
`metadata-wfm` and `metadata-rds` keep checked [RDS service fields](listen.md#writing-results-from-a-recording).
For `metadata-dab`, centre the tuning on one whole Mode I ensemble. For
`metadata-gsm`, centre it on one GSM or GSM-R downlink carrier. Both keep only
checked public broadcast fields.

On original recordings with retention enabled, `metadata-lte` and `metadata-nr`
also look for [checked public broadcasts](listen.md#find-lte-cells-in-a-recording).
Give the centre and width in Hz of the downlink range inside the usable band.
Use the recording centre and usable width for a whole tuning. At a band edge,
request only the downlink portion. A 6 MHz slice of a 10 MS/s recording works.
Search needs at least 40 ms and a width of 1.92 MHz for LTE or 3.6 MHz for NR.
The search rounds the width down to whole kHz. A narrower channel can miss
system information even when the master block passes.

The reader tries up to 400 ms at the start, middle and end, stopping at the
first window with checked cells. It keeps their public fields together under
`facts.transmitters` on one metadata observation. Without a checked cell the
observation stays labelled `declared`. No call, message or receiver position
comes from this search.

A service classification covers overlapping passbands in that recording
even if a narrow reader finished first. The worker holds files privately
until the pass finishes, then publishes only eligible results. The
restriction persists when later runs add readers. Replacing a recording invalidates
its old interval index and replay checkpoints in the same transaction
as its first successful replacement. A failed write leaves the previous
index usable.

The second command accepts the original metadata path even after the source
is offline. The path, frequency and width must match. Only retained intervals
are searched. This operation has its own `replays` checkpoint. It cannot
mark a full pass complete. Keep the original files for new frequencies,
missed windows and wider readers. The `intervals` table records the parent, tuning, window and
stored-stream SHA-256. Optional compressed SigMF pairs live under
`intervals/`. At 50 kS/s a minute of complex 16-bit
samples takes 12 MB before compression. Each pair carries its scale and
an index of one-second zstd frames. The reader uses the same quantised
samples on the first pass and later replays. A checksum failure leaves
earlier results intact.

Unresolved observations have a recording and original sample offset, tuning,
width, duration, level and a group based on tuning and measured levels.
Where possible the reader adds modulation, deviation, symbol rate, sync
and layout. Missing measurements stay null. Energy onsets have a five
millisecond resolution. Window times are explicitly marked. A group is a
search aid and does not identify a transmitter.

### Backfill selected events

Use the same private data folder as the original harvest. Preview the work
before adding `--apply`. The preview counts matching events, distinct
outstanding cuts, unavailable rows, recorded seconds and bytes. The time
estimate uses previous measured throughput for that reader build, or real
time for the first pass. Supply `--speed` to override the estimate.

```sh
airsweeper backfill --data results --kind signal --frequency-hz 200031000 --reader pocsag
airsweeper backfill --data results --kind signal --frequency-hz 200031000 --reader pocsag --apply
```

Backfill reads one recording at a time by default. Add `--jobs 2` to
`--apply` to read up to two different recordings at once. Choose 1 to 64
according to available memory. Each worker holds its own samples and results.
The writer saves results in selection order. Tunings of the same recording
run in sequence so each sees the restrictions saved by the previous one.
The preview estimates time for one reader, not a parallel run.

Combine `--decoder`, `--version` (the previous build digest), `--protocol`,
`--kind` (signal, call, frame or message), `--group`, `--frequency-hz` and
`--from` or `--to` with offset-aware ISO times. The lower bound includes
the event time. The upper bound excludes it. Each matching row selects
the original analysis window, including acquisition context. This may
also recover neighbouring events. New or updated readers replace their
own results within those windows. The queries exclude metadata-only rows.
A signal outside the requested channels still needs a fresh harvest.

A recording path can be reused. Selection checks each event's capture
identity against the interval index before checking replay history. The
search replica stores the first 128 bits of that identity. A stale event
reports `original no longer available` and leaves the new recording alone.
A matching slice can still supply samples after the original is offline.

When a navigation or DME reader declares `HISTORY_SECONDS`, replay first
feeds it the preceding contiguous indexed windows up to that limit.
A gap or capture boundary starts a fresh history. These windows count
towards the estimated time and bytes. They cannot replace earlier results
or mark earlier intervals complete. Missing required files leave the
affected selection unavailable.

The default tries an optional cached pair, then a covering version 3 SigMF slice
under `--slices DIRECTORY` if given, then the source if no matching slice is found.
Use `--read-from cache`, `--read-from slice` or `--read-from original` to require
one. The source must have at least the indexed cut's sample rate and any higher
minimum required by the selected reader. `packet-dme` and `gen2-query` require
2 MS/s; `dvbt-tps` and `dvbt2-l1` use the original recording's rate. For satellite
readers, the minimum is 64000 samples/s for `packet-sat-telemetry`, 96000 for
`packet-orbcomm` and `packet-inmarsat-c`, 160000 for `packet-iridium`, 240000 for
`packet-lrpt` and 50000 for each `packet-inmarsat-aero-*` reader. An insufficient cache is skipped in automatic mode.
If the required source is unavailable or too slow, the interval remains
unavailable and can be retried with a suitable source.

A slice must match the parent, sample clock, time origin and complete passband.
Filtering a wider slice can move individual detections by a few samples. Unindexed
zstd needs the preceding stream, so its byte estimate allows the whole file.
Keep the local `intervals` index even when copying the IQ elsewhere.
For new index entries the slice must carry the same parent SHA-256, source
rate, centre and start, with the whole requested width in the flat passband.
Original reads compare the file and metadata stamps before and after decoding.
A changed original records a `ChangedInput` failure. Re-harvest the changed
recording or supply a matching slice to replay the old selection. Missing
intervals produce a non-zero exit and a count. A run with `--apply` still
saves the available ones. A retry skips successful cuts, including empty
ones. The `interval_work` table distinguishes found, empty and skipped
windows by source sample range, decoder and build. No row means no
completed attempt. `replay_times` supplies the next estimate.
If one source is damaged, other selected jobs still run. The command
returns a non-zero status. Read `backfill_failures` for the affected
intervals, error types and attempt counts. A successful retry clears
its entries without repeating successful jobs.

For a search replica use `--source postgresql` with psycopg 3 installed.
Use libpq settings or `--dsn-file` with an owner-only settings file.
The connection reads the radio schema in a read-only transaction. The
local harvest database still supplies sample ranges and receives all
writes. Resynchronise the replica after a successful run.

### Replay clear telemetry from stored frames

Use this on a **disposable offline PostgreSQL search copy**, with the `search`
extra installed. Both ordinary search copies and dedicated monthly replicas
are supported. Replay does not open recordings. Only use frames you are allowed
to decode, and keep the copy private. Stop any importer before applying.

Preview one protocol and numeric recording ID, with an inclusive start and an
exclusive stop. This example uses invented values. Replace them and supply a
private connection settings file readable only by its owner.

```sh
python -m airsweeper.telemetry_replay --dsn-file ./offline-copy.dsn \
  --protocol wmbus --recording-id 42 \
  --start 2025-01-05T00:00:00Z --stop 2025-01-05T00:05:00Z --limit 100
```

Preview is read-only and reports counts, not frame contents. If they match your
selection, repeat with `--apply`. The window can cover at most 31 days. The
limit must be between 1 and 1000 and counts eligible rows before their wire
checks. If too many rows match, narrow the window. If a writer is busy, wait
for it to stop and preview again.

Replay adds facts and missing readings. It does not change raw frames, existing
readings or the harvest database. A later import that replaces a frame also
replaces its replay facts and readings. After an apply that changed rows, let
the viewer's refresh worker catch up before checking device summaries. The
command marks that recording for refresh; it does not run the worker itself.

Run the command with `--help` for supported protocols. Marked, uncertain and
protected frames stay untouched. A good wire check does not make an unsupported
payload readable. Replay recovers clear and published-default-key meter
readings, including Diehl PRIOS LFSR frames, but not Wize application readings
or compact meter data without its matching record layout.

## Plan satellite passes

Use `python -m airsweeper.satellite_passes_cli --help` from the installed
Python environment. Start with invented elements and a synthetic radio.
The `cache` command accepts a local two-line elements (TLE) file. Only an
explicit `cache --fetch` contacts CelesTrak, and it sends only the chosen
catalogue IDs. Each cache records when it was written. Planning is offline
and refuses elements whose orbital epoch is more than seven days from any
part of the requested time window.

Keep the station in a local JSON file with `latitude`, `longitude` (degrees,
north and east positive) and `height_m` (metres above the reference
ellipsoid). Give that file to `plan`, not to `record` or `harvest`. Specify
an offset on both times and supply each downlink as `NORAD:HZ:WIDTH:MODE`.
`WIDTH` is the occupied bandwidth before Doppler shift. The preview lists
numbered passes and the wider harvest channel to use for each one. The
plan and recording omit the coordinates, but pass times and Doppler
curves depend on location. Keep the files and the preview local.

Review the plan before running `record` with the chosen `--select` numbers
and an explicit radio configuration file. Use `--simulate` with a
`driver = "synthetic"` radio to check the path without waiting or touching
hardware. Only use `--receive` when you have permission to make the recording.
It uses configured Airspy, RTL-SDR or SDRplay receivers with explicit serials, or HydraSDR.
Check each receiver's [aerial power](radios.md#aerial-power) before starting. The runner tries other configured receivers if a
radio is busy, reserved or unsuitable. It records one pass at a time, skips
selected overlaps and reports incomplete selections with a non-zero exit.
A planned recording announced later can still take precedence.

Run `airsweeper harvest --channel <channel> <recording.sigmf-meta>` with
the channel shown by `record`. The Doppler data is already in the sidecar;
no separate manifest is needed. To use an existing recording instead, run
`attach` with the reviewed plan, selection and local SigMF sidecar before
starting harvest. It changes only the metadata, clips the prediction to
whole seconds on the recording clock and refuses known sample gaps or
losses. If you use `AIRSWEEPER_PASSES`, an entry for that recording still
takes precedence over the embedded data.

## Resume a harvest

Repeat the `harvest` command after an interruption. The `work` table records
each attempt. A changed reader build can require a new folder or a backfill.
Adding a channel leaves the previous results in place. Use a separate data folder
for independent experiments.

By default every window runs. The optional energy gate tests the mean and the
peak over short steps. It marks a quiet minute as skipped, distinct from a detector
that ran and found nothing. The audit percentage selects a repeatable sample of
quiet channel minutes for a full check. The `sampled` column identifies these.
Silence in a gated run cannot justify discarding a recording.

## Plan a shared harvest

For a first run, [try the two-worker example](shared-harvest.md).

Use `airsweeper cluster-plan` to preview the work before you start a queue.
Give it either a folder of SigMF pairs to scan with the generic band plan,
or an existing `catalogue.db` with its `recordings/` folder beside it. The
catalogue saves scanning again. It uses each recording's own observations.
Neither route needs a database server. Run the command where the recordings
have the same absolute paths as they will on every worker.

```sh
airsweeper cluster-plan captures
airsweeper cluster-plan scan/catalogue.db
airsweeper cluster-plan scan/catalogue.db --reader packet-pocsag --output jobs.jsonl
```

The preview is the plan. Treat it as private. Standard error explains the
estimates and exclusions, counting recordings from one in name order.
The planner leaves out a recording if a detector failed during its scan, or
crashed and was left out. Fix the cause, then [analyse it again](#analyse-again).
For each named signal, the planner includes the channel detectors that declare
the type and adds readers for calls, messages or measurements. For example,
POCSAG gets both the detector and the packet reader. Broadcast FM, DAB and
public mobile services keep their audio restrictions. The planner leaves out
unknown signals, interference, parts of wider signals and types with no reader.
It uses the measured centre and widest covered width per reader, limited to
25 kHz for narrow word counts.

The preview lists required external programs and checks for executables on
this machine. A missing program leaves the plan unchanged. Install it on
the workers or narrow the selection. See [voice](listen.md),
[FLEX](listen.md#save-paging-data) and [amateur modes](listen.md#read-amateur-transmissions).
Use `--detectors-only` for the channel detectors alone, or repeat `--reader`
to keep particular readers. Repeat
`--channel HZ:WIDTH:DETECTOR` to add a [reader](#reader-selection) to every
recording that covers the channel, or to replace a width at the same centre.
Use this for choices the signal type cannot settle, such as a sideband,
an amateur dial frequency or a satellite pass.
`--output` creates a new owner-only file. You can also edit individual lines
to change channels, processing seconds (`cost`) or memory (`memory_mib`).
The `passes` count is an estimate, not a setting. The cost allows one second
per channel per second of recording, plus the recording length for each extra
pass. Memory covers the largest pass. Check these estimates against a trial
run. Keep the finished file unchanged on all machines. The release and every byte of the plan determine
which queue the nodes use.

### Keep channel rules in a file

Put rules you want to reuse in a TOML file. This example uses invented frequencies:

```toml
[[rules]]
kind = "channel"
reader = "observe"
centre_hz = 200_001_000
width_hz = 10_000

[[rules]]
kind = "mobile"
reader = "metadata-lte"
width_hz = 2_000_000
step_hz = 1_200_000

[[rules]]
kind = "exclude"
reader = "observe"
low_hz = 200_020_000
high_hz = 200_030_000
```

A `channel` rule needs the whole passband to fit inside the usable recording.
A `mobile` rule places `metadata-lte` or `metadata-nr` windows across that band,
with a fitting window at each edge. Use a whole-kHz width large enough for the
[reader](#check-known-channels) and a step no larger than the width. A shorter
last step is allowed so there is no gap at the far edge. A band narrower than
one window gets a single window if the reader can use it. If a rule needs more
than 256 windows on a recording, increase `step_hz` before making a plan.

Additions run in file order after the scan selection. The last addition at the
same centre for the same reader sets the width. A `--channel` choice can replace
it. `--reader` and `--detectors-only` filter only the scan selection.
Exclusions apply last, including to `--channel` choices. With both bounds given,
an exclusion removes passbands that overlap that range, including at an endpoint.
Without bounds it removes every channel for that reader.

```sh
airsweeper cluster-plan captures --rules read-rules.toml --dry-run
airsweeper cluster-plan captures --rules read-rules.toml --output jobs.jsonl
```

Dry run explains additions, exclusions and unmatched rules by rule number. It
scans the input but writes no plan and does not contact the queue. Keep the
explanation private too. Use these options with an immediate or saved scan,
not with `--defer-scan`. The saved plan contains the checked rules, not the
path to the file. A changed rule gives a different queue key even if the
selected channels stay the same. Comments and formatting do not change it.

### Share a long recording

On a newly seeded queue, the parent worker runs the first pass to verify the
source, then takes the second pass. A two-pass job runs entirely on the parent
worker. Only jobs with at least three passes can use helpers, and sharing
may not make the job finish sooner.

Helpers can read later passes on the same node or another compatible node.
Each needs the full memory and thread allowance of the job. Nodes must have
the same `release` and `env` settings, and a job restricted to one node stays
there. A custom `processor` disables pass sharing. Queues without the pass
progress columns keep each recording on one worker; seed a new queue to
enable sharing. The node's input hook must allow simultaneous reads of the
same file.

Keep both the spool and the shared result folder private to the worker account.
The hidden `.passes` folder can contain provisional audio and frequency
traces that must never be served as results. Allow space for these copies
until the accepted recording has been checked and its journal removed.

If a helper fails, the recording worker reads its pass. While waiting for a
helper, the recording worker counts that helper's verified progress towards
its idle deadline. The recording's total time limit still applies.

In `cluster NODE.json status`, `open_passes` counts outstanding banks of
recordings that have finished their first pass. `remaining_cost` estimates
work left, including a share for the final join. Both fields require the pass
queue. Compare elapsed time and minor page faults on the same
invented input before changing worker limits. More workers can mean more
faults even if the recording finishes sooner.

On Linux the reader asks for transparent huge pages for large, reusable
power buffers. Check `/sys/kernel/mm/transparent_hugepage/enabled` and,
where available, `hugepages-64kB/enabled` and larger sizes in that directory.
`madvise` lets the kernel use them for selected buffers; `never` disables
that size. The reader works with ordinary pages and does not change the host
settings.

### Start reading before all scans finish

For a new queue from a SigMF folder, use `airsweeper cluster-plan captures --defer-scan --output jobs.jsonl`.
This lists inputs and freezes the reader choices without running the examiner.
Keep the recordings and plan unchanged. Use the same seed, resume and run commands
as for a [fixed plan](shared-harvest.md). Do not adopt earlier results or use
this mode for a release move. Check required programs yourself when the readers
are not known until discovery.

`airsweeper cluster NODE.json status` lists `unscanned` by estimated processing
seconds (`cost`). Match `ordinal` to the line number in the plan. Workers scan
large jobs ahead of smaller reads. Each finished scan releases its read straight
away. A scan with no eligible channels counts as omitted. A failed scan stays
visible for retry. If the read needs more memory than any eligible node has,
`ReadCapacity` means to check the limits before retrying. A read retry uses the
same channel selection.

A node with an `input` hook takes uploads in order of estimated work per byte.
The hook runs on that node for both scan and read. Cache the upload there to avoid
copying it twice. The hook must accept a discovery row without a channel list.
The pre-flight check cannot inspect files the hook has not fetched yet.

## Check a shared harvest node

Run `airsweeper cluster-check NODE.json` on each machine as the worker user,
with the worker's mounts. Give only that user access to the settings and
connection files (mode 0600) and local spool (0700). Create the results folder
on the shared disk first. To catch an empty mount or a different share,
put a unique line in `.airsweeper-share` there and set the optional
`share_id` in each node's settings to that line without its newline.

The check reads the plan and inputs, checks directory access, space for the
first job, reader programs, database permissions and extensions. It flags a
clock difference of more than two seconds. It uses a read-only transaction,
writes no test files and starts no decoders. Match the printed plan key on
all nodes. A match confirms the plan bytes and release label. It cannot
prove identical binaries or that a future write will succeed. Correct any
errors and repeat until the command exits zero before seeding.

### Start the example database

Run these commands from a checkout with Docker Compose, Python 3.9 or later and
`just`. Use an ordinary account that can run Docker.

```sh
just image
just cluster-setup "$HOME/cluster-setup"
cd "$HOME/cluster-setup"
docker compose up -d --wait db
```

The recipe creates a new private folder outside the checkout. It pins
the built image by ID and generates separate passwords for the database
owner, harvest writer and read-only viewer. The database starts on the Compose network
without publishing a port. Its initialisation SQL runs on a fresh database.
Keep `database/` private and local. The two workers use only the writer login.

Put SigMF pairs in `shared/input/recordings/`. The `prepare` service can
write there. The workers mount the input read-only. Each worker has its
own `config/` and `spool/`. Only the inputs and results belong on a shared
disk. Start only one copy of each worker. The example user service takes the worker name
as its instance and checks the node on every start.

```sh
docker compose run --rm prepare cluster-plan /input/recordings --output /input/jobs.jsonl
docker compose run --rm one cluster-check /config/node.json
docker compose run --rm two cluster-check /config/node.json
```

### Connect a second machine

For Linux hosts with Docker Engine and SSH, set this up before starting
the database. Keep the database and viewer on the first host. In its
project folder, add this `compose.override.yml` to publish PostgreSQL
only on the loopback interface.

```yaml
services:
  db:
    ports: ["127.0.0.1:5433:5432"]
```

Use the same numeric user and group IDs on both hosts. Transfer the same
image with `docker image save` and `docker image load`. Copy only `compose.yml`,
`.env` and `two/config/` privately to a new folder on the second host.
Keep files at mode 0600 and directories at 0700. Create a local
`two/spool/` there. Mount the first host's `shared/` at `shared/` in the
new folder with write access to results. Never share the spool.

Give the second host its own `compose.override.yml` so that worker two
can use a tunnel running on that host.

```yaml
services:
  two:
    network_mode: host
```

On the second host, replace `host=db` with `host=127.0.0.1 port=5433` in
`two/config/writer.dsn`. Replace `FIRST` with the first host's SSH name
and leave this tunnel running in a separate terminal.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:5433:127.0.0.1:5433 FIRST
```

Run the [second worker commands](shared-harvest.md#add-the-second-worker)
on the second host. Run the controls, loader and viewer on the first.

## Check local harvest space

A storage outage no longer holds a worker indefinitely. After the last
publication retry, fix the storage problem before retrying the failed job.
A sealed result without a receipt is not a completed job.

When a node reports retained bytes, stop that node and list its local
attempts. Use its own settings and the same plan and results mount.

```sh
airsweeper cluster NODE.json clean-preview
```

The list shows sizes, not permission to delete. Check the reason for a
missing or damaged published copy first. Restore the share if necessary.
To check one entry again and remove it only if safe, substitute the exact
attempt name from the list:

```sh
airsweeper cluster NODE.json clean-attempt --attempt 1-2.accepted
```

The command checks the completed job and reads the published result again.
It refuses a busy node, an uncertain copy or a sealed losing attempt.
Stale and interrupted attempts are never removed automatically. Only known
unsealed working files for a completed ordinal can be cleared from those
attempts. A refusal leaves the attempt for investigation. Never clear a
spool by deleting its contents or move files out of the results mount.
The supervisor can also remove a rejected helper's private pass archive and
receipt after checking their provenance; uncertain copies are retained.

## Move a shared harvest to another release

Use the new installation for all the commands below. Keep the exact same plan
file, dedicated PostgreSQL replica and results mount. Only the release changes.
You can move again from the latest accepted release. Keep every queue,
inventory, sealed result and frozen legacy database that supplies
a reader or a way back. A reader can still use a result from the first release
after several moves. The procedure does not transfer clip stores. Do not use
the ordinary loader for a moved queue.

### Change over to reader stamps without service files

Finish the active pass on its pinned build. When you first switch from a
release that counted service files, expect every reader stamp to change once.
Keep the originals and sealed results. Preview the move below or run `backfill`
without applying it before scheduling another pass. Do not rewrite stored
stamps. Keep results without originals rather than scheduling a new read.

After the switch, changes confined to the `viewer/`, `web/` and `live/`
packages no longer make recorded intervals stale. Shared files such as
`config.py` still count in full, even for an edit to a viewer setting.
Check runtime and tool versions too.

The release that retires the [private pages](viewer/replacing-old-pages.md#older-commands)
also removes `listen_feed.py`. It was a shared input outside `web/`, so expect
all reader stamps to change at that upgrade even though the decoding rules
have not changed. Finish pinned work first and preview the move before applying it.

### Check the two releases

Run on a machine that can see the original files under their plan paths.
A missing original counts as unavailable, even if a worker could fetch it.
Make a private inventory for each release. Use the `airsweeper` package
directory from the pinned old image or checkout and the installed new package.
The command reads the old files without importing or executing them.
Supply the exact release strings from the node settings. Supply verified
versions for the runtime, numerical libraries, native tools, external data,
hooks and settings from provisioning. The inventory cannot infer a deployed
binary from a source checkout. This example shows the shape of a tools file:

```json
{"runtime":{"python":"example","libraries":"example","settings":"example"},"readers":{"observe":{},"listen-am":{"ffmpeg":"example"},"packet-sensor-rtl433":{"rtl_433":"example"}}}
```

An empty reader object asserts that it needs no external tools. It cannot
waive a known dependency. For example, the tyre, Toyota, Eurochron, X3D and
sensor readers all need an `rtl_433` version. `packet-flex` does not require
multimon-ng. Record its version if the worker uses it for compatibility, as
its presence can change the checked pages. For digital voice give the actual
DSD binary name and version alongside `ffmpeg`. Omit a reader if you
cannot establish its dependencies. Unknown evidence means rerun, not
compatibility. The planner checks module and data hashes as well as the
stored reader build, work, intervals and arithmetic. Unclassified changes
can therefore invalidate more than one reader. A frozen legacy recording
has no individual seal and is never reported as proved compatible.

```sh
umask 077
python -m airsweeper.harvest.move inventory OLD_RELEASE OLD_PACKAGE OLD_TOOLS.json > old.json
python -m airsweeper.harvest.move inventory NEW_RELEASE NEW_PACKAGE NEW_TOOLS.json > new.json
python -m airsweeper.harvest.move dry-run NEW_NODE.json old.json new.json --rerun observe --ordinal 1
```

Repeat `--rerun READER` and `--ordinal N` to force selected work. Ordinals
restrict explicit choices, not the checks on other recordings. To retain
an uncertain reader, including a known policy or tool change, name it with
`--keep READER 'reason for retaining this result between the two releases'`.
It is recorded as `kept, not proved`. A forced rerun wins. Supply
`--legacy PATH` to the frozen database for a queue with legacy rows.

To limit a move to the ordinals you name, add `--keep-others 'reason'` to
both `dry-run` and `stage`. Give at least one `--ordinal`. Each other finished
recording keeps all its readers with that reason, marked `kept, not proved`.
Other unfinished recordings stay out of the new queue. Their ordinals stay
reserved in the plan, so you can name them in a later move. An ordinary
later move includes them again. Open leases and reservations still need
settling before staging.

The preview's `recording_counts` gives `kept`, `rerun` and `left_out`.
A recording with any work to do counts once under `rerun`. Check the
individual reasons too. An unavailable unfinished input still blocks
staging unless you leave it out.

Check each reason and the dependency list. Overlapping passbands can share
protection decisions. The preview includes those extra readers and counts
estimated fetch bytes and processing seconds once per recording needing work.
Unknown estimates are counted separately. No queue is created by the preview.

### Stage and accept

Stop scheduled loads and feed exports. Drain all old workers and wait for
them to exit. Resolve held reservations first. Keep old binaries stopped:
they do not know about the new loader guard. Run `stage` with the same
arguments as `dry-run`. Add `--expand` only after checking the extra readers.
The command rechecks the sources. If a finished recording has disappeared,
all its previous results remain in use. An unfinished recording with no
original and no result needs its input restored before staging.

Rejecting a loaded result leaves that attempt visible until its replacement
loads. If stage reports a replica mismatch, finish and load the replacement
on the old queue, drain again and repeat the preview. Do not clear the
replica source or the old loaded mark by hand.

```sh
python -m airsweeper.harvest.cluster OLD_NODE.json drain --all
python -m airsweeper.harvest.move stage NEW_NODE.json old.json new.json --rerun observe --ordinal 1 --expand
python -m airsweeper.harvest.cluster NEW_NODE.json resume --all
python -m airsweeper.harvest.cluster NEW_NODE.json run
python -m airsweeper.harvest.cluster NEW_NODE.json status
python -m airsweeper.harvest.move accept NEW_NODE.json
```

Stage needs permission to create tables and indexes in `radio`. It adds
`harvest_move` for the release evidence and phase, `harvest_selection` for
frozen source references and decisions, and `harvest_winner` for the reader
index. It installs a separate paused queue in the existing job and control
tables. Give supervisors read access to the move and selection tables.
The operator needs read and write access to the new tables and the usual
loader rights. On the first stage after an upgrade, run as the owner of the
old move index. Stage replaces that index in the same transaction, keeping the
accepted move and its winners. No old job or seal is rewritten.

Run a supervisor on each new worker. Check for errors before accepting.
Pass the same `--legacy PATH` to `accept` and `revert` when needed.
Acceptance and reversion commit one recording at a time.
Calls, messages, the reader index, loaded marks and conversation membership
switch together. A new reader with no rows still replaces the old reader.
A failed recording keeps its old view. Earlier recordings can already have committed.
Fix the cause and repeat `accept`, or revert directly. Do not export until
the switch completes.

### Move again

For a move from B to C, use B's saved target inventory as `old.json` and
make a fresh inventory for C. Repeat the preview and stage steps with C's
settings. Keep B drained. The preview compares each reader with the release
that produced it, which can still be A. Supply the frozen database whenever
a reader still uses it or a rollback would restore it. A missing original
keeps the previous set of readers. PostgreSQL loads one result at a time, so
there is no attachment limit on a move.

Only one move can be in progress. Finish or revert it before starting another.
A load hold belongs to a particular plan and node. Check the producing queues
as well as the new queue if a hold interrupts publication. Resolve each hold
on its own queue and repeat the interrupted command.

### Publish or go back

The viewer reads the accepted search copy. To inspect the selected sources,
export the move index after the switch completes.
For the index command give the export account read access to `harvest_move`
(columns `plan`, `previous`, `phase`), `harvest_selection` (`plan`, `ordinal`,
`prior_legacy`, `prior_digest`, `prior_artifact`, `decision`) and all columns
of `harvest_winner`. Keep the index private.

```sh
python -m airsweeper.harvest.move index NEW_NODE.json > index.json
```

To abandon a staged, failed or accepted move, drain the new workers, wait for
them to exit and run the following command. It needs no original samples.

```sh
python -m airsweeper.harvest.move revert NEW_NODE.json
```

Repeat the index command with the same new settings to check the old view.
Reverting C restores B's accepted readers and media paths without
decoding. Leave B drained and use its move index for subsequent exports.
To go back further, revert B next. Resume ordinary loads and workers only
when you have returned to the original queue.
Before staging, a dry run needs no rollback.

## Free the disk

```sh
airsweeper remove --before 2026-06-01
```

This deletes samples and keeps their results. It says how much it will delete, and asks first.

## SondeHub settings

`airsweeper integrations sondehub` is off by default. Sending checked weather balloon fixes to
local software needs both `enabled = true` in `[sondehub]` and `--execute`. Your receiver position
stays out unless you separately enable `[sondehub.receiver]` and choose a rounding grid.
See [Preview a SondeHub handoff](sondehub-operations.md) for the settings and how to keep the
delivery record so retries do not repeat accepted fixes.

## Ask who might use a frequency

The UK pack comes with a cut-down copy of Ofcom's licence register. A signal's page lists up to 20 possible matches by frequency. Named entries come first, then compatible emissions, then nearer sites if you set a location. A match is a possibility, not proof. To get the current register:

```sh
airsweeper fetch-register
```

## When something fails

- **Recordings, "failed".** The page says why. A recording that takes too long or too much memory fails alone; the others go on. For examination failures, raise `time_factor` or `memory_mb` and run `reanalyse`.
- **Preparation took too long.** Check disk space and whether the disk is responding before retrying. Survey rows, sample scaling, compression and archive checks all count as progress. The overall time limit still applies. If a preparation child stops, the analyser removes its own temporary archive when it collects the child. It leaves older temporary files alone. Do not delete files by suffix: another writer may still be using them.
- **Detectors that failed.** A recording's page names them. If parallel examination crashes or stalls, the analyser retries on one thread with all selected detectors. A failure traced to one detector triggers a retry without it for that recording.
- **"This host name is not allowed".** Add the name to `hosts` under `[web]`. The page only answers to names that it knows, so that a web site you visit cannot read it through your browser.
- **Everything looks weak, or "overload" is everywhere.** See [gain](radios.md#gain).

The page has no login. Keep it inside your own network.

## Keep a personal signal collection

Choose a private folder outside the recordings directory. Relative paths start beside the configuration file.
Add the setting to the existing storage section.

```toml
[storage]
collection = "my-signals"
```

Run these commands from the folder containing your configuration, or pass
`--config FILE` before the command name.

```sh
python -m airsweeper.web.collection build
python -m airsweeper.web.collection legacy OLD_FOLDER
python -m airsweeper.web.collection note ENTRY "Heard again in the evening"
python -m airsweeper.web.collection rename ENTRY "New name"
python -m airsweeper.web.collection pin ENTRY EXAMPLE
python -m airsweeper.web.collection merge OLD_ENTRY KEEP_ENTRY
python -m airsweeper.web.collection export NEW_BACKUP_FOLDER
```

Open `my-signals/site/index.html` locally. Each page gives the entry and example identifiers.
The site includes downloadable samples and may contain speech. Keep it private.
A merge keeps the destination name if both names were corrected, combines notes and keeps the old link.
Use `unpin` to put an automatically generated example back into selection.
Imports preserve pinned clips and media you added yourself. The collection keeps all
signal types and their sample media. Sound for encrypted calls is hidden from the site.
A weaker identification cannot undo the stronger one.

The legacy importer reads the original static index and its media together.
Imported examples start pinned. Older excluded entries keep an explanation at the old address.
Use `restore BACKUP_FOLDER` with a configuration pointing at a new, absent collection folder.
Restore checks the SHA-256 digest before copying. Use only your own trusted backups.
Keep the database even if you discard the generated site. Run `build` to recreate the pages.

### Enter a sighting by hand

Give the frequency in whole Hz, a time with its UTC offset, the signal type and a note.
For example, with invented data:

```sh
python -m airsweeper.web.collection add 12345678 2026-01-01T10:20Z Tone "Two short pulses"
```

Each run counts as another sighting. The entry shows the original type and note under
**Entered by hand**, even after a merge. A manual sighting does not confirm an identification.
The usual exclusions apply. Keep sensitive details out of notes. They appear on the site
and the command may stay in your shell history.

### Encrypt and check a collection backup

The ordinary `export` is not encrypted. For encrypted backups install `age` and `age-keygen`
on the machine running the command. Generate a dedicated identity once:

```sh
umask 077
mkdir -p "$HOME/.config/airsweeper"
key="$HOME/.config/airsweeper/collection.agekey"
age-keygen -o "$key"
python -m airsweeper.web.collection backup "$HOME/collection-backups" --identity "$key" --keep 7
```

Keep the identity readable only by the account running the backup. It needs the secret key
for the read-back check. Store a second copy offline, separate from both the machine and the
backups. Never sync it with the backup directory. Anyone with the key can read your backups.
Without it you cannot recover them.

Choose a separate private backup directory on a filesystem that supports hard links.
Allow room in the collection for two temporary database copies. The command decrypts the
new file, compares it with the snapshot and checks the SQLite database before publishing
the `.age` file. Only then can it prune older files. It keeps the last seven by default,
using a local record of names and checksums for this destination. It prints the new path.
If you lose that record or interrupt publication, extra files may remain.

To test recovery on another machine, install airsweeper and a compatible version of `age`.
Set `storage.collection` to a folder that does not exist yet. Bring the key separately and
use only a trusted file. Run this beside the new configuration, then open the rebuilt site:

```sh
python -m airsweeper.web.collection recover BACKUP.age --identity PATH_TO_RECOVERY_KEY
```

For daily backups, copy the example [service](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-collection-backup.service)
and [timer](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-collection-backup.timer)
into `~/.config/systemd/user/`. Adjust the Python path, configuration directory and destination
in the service first. Check that `age` is on the service's search path. Test the service before
enabling the timer:

```sh
systemctl --user daemon-reload
systemctl --user start airsweeper-collection-backup.service
systemctl --user enable --now airsweeper-collection-backup.timer
```

### Add new finds

After each sweep or harvest, run the build again with any combination of trusted local inputs.

```sh
python -m airsweeper.web.collection build --survey catalogue.db --sensitive weak --listen calls/listen.db
```

To add warnings to an existing collection, run the build again with `--survey catalogue.db`.
Rebuilding the pages without the survey cannot recover warnings from the original sightings.
**Sightings with warnings** counts the sightings affected by each problem, including those
without a saved clip. The measurements describe only the best sighting. A clean example
does not rule out lost samples or a disputed identification on another visit.

The survey includes weak burst and periodic searches. The optional sensitive scan directory holds JSON files with
a UTC `start`, an optional SigMF `recording` and a `finds` array. Each find gives `f` in MHz and can give
`type`, `certainty`, `method`, `count`, `best_db`, `width_khz`, `burst_ms`, `offset_s` and a SigMF `clip`.
Only use inputs you trust. They can point to local files. Use `--audio DIRECTORY` for relocated call MP3s.

An entry groups a type in a broad frequency band. Unidentified signals use width and burst length.
A sighting counts once per source event, even after another build. A survey observation and a decoded
packet can describe the same transmission. The total counts observations across sources.
Legacy snapshots have their own identifiers. Merge matching entries by hand when the old names differ.

Three automatic examples compete by signal strength, or duration for calls without a level.
Pins are extra. New channel cuts cover up to two seconds and 192,000 complex samples.
A full cut takes at most 768 kB before plots, burst detail and sound. Imported files and call MP3s retain
their original size. Allow space for both the collection and the offline site.

The plots show time from left to right. Download both SigMF files with matching names to open a cut.
AM and FM previews show what demodulation sounds like. Digital calls use available decoded audio.
The collection keeps all sighting types and their sample media, including ACARS, VDL2, ADS-B,
Mode S, AIS, broadcast and mobile signals. Encrypted calls have no sound.

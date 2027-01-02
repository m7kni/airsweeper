---
description: Export analogue and digital voice calls and checked positions from recordings you may use.
kind: guide
reader: operator
---

# Export calls from recordings

Run `listen` only on recordings you have authority to decode. It saves speech, identifiers, times and positions in a private folder. Read [law and privacy](law-and-privacy.md) first.

[Install airsweeper](getting-started.md#install-from-source) on the machine that can read the recordings. The container includes [FFmpeg](https://ffmpeg.org/) with MP3 and AAC encoders. Outside the container, put FFmpeg with libmp3lame or AAC on your PATH. For digital voice install [dsd-fme](https://github.com/lwvmobile/dsd-fme) separately with per-call WAV files, the event journal and Codec2 for M17. Check the [licences and patent notice](https://github.com/m7kni/airsweeper/blob/main/THIRD_PARTY.md). APRS needs neither program.

External radio decoders use your `PATH` and the settings supplied for that decoder. Install their libraries where the system can find them without extra shell variables. The standalone and pooled voice readers still accept `AIRSWEEPER_VOCODER=legacy`.

For Yaesu System Fusion, install `dsd-neo` on PATH to retain short voice
fragments that `dsd-fme` can miss. Both automatic and explicit Fusion replay
prefer this executable, including when a DSD-FME pool is configured. If it
is absent, standalone replay tries `dsd-fme-neo` if installed, then `dsd-fme`. A failed Neo run stays eligible for retry.

Give the centre frequency in MHz. To include extra recordings, repeat `--in` with a folder, a metadata file or its data file. For example, with invented frequencies and dates, run

```sh
airsweeper listen 440
airsweeper listen 440 440.025 --in archive --in cuts --out channel-audio \
  --from 2026-01-01T00:00:00Z --to 2026-01-01T00:03:00Z --format aac
```

The first command looks in the recordings under `--data` or `AIRSWEEPER_DATA` and writes MP3s under `calls`. The second command also searches two folders and restricts the input interval. Give the UTC offset in both times. The end is exclusive.

## Check installed decoder programs

Run `airsweeper decoder-programs` inside the installation you want to check, or
add `--json` for a scripted check. It lists the machine architecture, exact
program names, which programs are present and which readers can use each one.
It does not open a radio or a recording. A missing program does not make the
command fail. Some readers have a fallback or only use a program when you
select an option.

A version comes from a local version probe or a `PROGRAM.version` file beside
the selected executable. `unknown` (JSON `null`) means no version was found. A
present program is not proof that it can decode: it may need compatible
libraries, a particular file interface or additional configuration. The
listing does not change which decoder a reader selects.

## Check a broadcast block offline

Use `airsweeper listen station MODE --rate-hz RATE FILE` on one centred block of
little-endian complex float32 samples. Run `airsweeper listen station --help`
for each mode's exact rate, length and alignment. The command does not tune
a receiver. It prints one JSON result on success and exits non-zero without a
result for an incomplete or unchecked block.

For `dab`, give 209471 samples at 2048000 Hz. That covers one Mode I frame
and enough of the next to find a complete Fast Information Channel. The
command reports the ensemble ID and supported ensemble and service labels
from checked blocks. It does not read programme audio or programme text.
The sweep records only counts and label presence, not the names or ID.

The mobile modes report a GSM frame number or an LTE or NR physical cell ID.
They do not read user traffic. GSM timing was checked on private real recordings.
The other checks used invented signals.

For extra public broadcast fields, add `--public-fields` to the offline station command:

- For GSM, supply 20592 samples instead of 592, from the start of the synchronisation
  burst to the end of the fourth following slot-zero burst. The checked synchronisation
  block gives the frame number and BSIC. Only a scheduled, checked System Information
  Type 3 block adds MCC, MNC, location area code and cell ID.
- For LTE, supply 1920 to 11520 whole samples at 1920000 Hz. A checked master
  information block gives the physical cell ID and nominal bandwidth in Hz.
  With 11520 samples, the command also checks System Information Block 1 (SIB1)
  in subframe five. It supports one fixed 1.4 MHz FDD schedule starting at a
  system frame number divisible by eight. Only a checked SIB1 adds the network
  code (`plmn`), tracking area code (`tac`) and cell ID (`cell_id`). If SIB1 is
  missing, incomplete, damaged or unsupported, you still get the checked basic fields.

## Find LTE cells in a recording

Run `airsweeper listen station lte-search capture.sigmf-meta` for a single
saved tuning. For raw little-endian complex int16 samples, use
`airsweeper listen station lte-search --rate-hz 7680000 --centre-hz 1840000000 capture.ci16`.
Use `--datatype cf32_le` for complex float32. Supply at least 40 ms. The reader
searches the first 40 ms and checks up to 400 ms for broadcast information.

Each JSON line gives a cell with a checked master information block. The search
supports FDD with normal prefixes and one, two or four antenna ports. SIB1 needs
the whole occupied channel and a localised format 1A grant. A checked SIB1 adds
the band, advertised network codes, tracking area and cell identity. Otherwise
the `sib1` field explains the gap. No checked cell means no output and a non-zero
exit. This search was tested on saved real signals and invented samples.

## Find 5G NR cells in a recording

Use `airsweeper listen station nr-search capture.sigmf-meta` with the same
file formats as the LTE search. This checks Case A synchronisation blocks
below 3 GHz. The frequency locates the block and may differ from the carrier
centre. A checked MIB gives the physical cell ID and control configuration.

The SIB1 reader supports 15 kHz spacing, CORESET zero indices 6 and 7,
search space zero indices 2 and 8, and a localised 28-block QPSK allocation
with default A row 12 and MCS zero. Missing control resources count as erasures.
If the scheduled data falls outside the recording, the command keeps the MIB
and reports the gap. Only checked SIB1 data can add the first network group,
tracking area, cell identity, band and bandwidth. Some optional layouts leave
out band and bandwidth. Tested on saved real broadcasts and invented samples.

## Save analogue transmissions

Choose a mode explicitly, for example `airsweeper listen 440 --mode amateur-fm`.
These modes require FFmpeg alone. To keep each file and its measurements in a
private database, add `--database calls/listen.db`.

| Mode | Channel width | De-emphasis |
| --- | --- | --- |
| `airband-am` | 8 kHz | none |
| `am`, `military-am` | 10 kHz | none |
| `nfm`, `business-fm`, `short-fm` | 12.5 kHz | 300 µs |
| `amateur-fm`, `repeater-fm` | 15 kHz | 300 µs |
| `marine-fm` | 18 kHz | 300 µs |
| `usb`, `lsb` | 3 kHz on the chosen side of the supplied carrier | none |
| `broadcast-fm` | 200 kHz, mono | 50 µs |

Give the suppressed carrier frequency for sideband speech. Broadcast FM needs
100 kHz of usable recording bandwidth on each side of the centre. Squelch tests
20 ms blocks and keeps up to
80 ms either side of each transmission. A transmission must span at least 100 ms.
The reader filters and levels each file and rejects unmodulated carriers. It checks
longer narrow channels for speech. Weak calls and short access tones can be missed.

In `nfm`, strong noise above the speech band can close squelch even when the
carrier strength is steady. A sustained phase reversal after a confirmed CTCSS
tone or a turn-off tone after a confirmed DCS code can end the clip before the
noise burst. The recording stays intact.

To keep private calling sequences, use `--mode nfm --database calls/listen.db --save-data`.
The reader looks for DTMF sequences of at least three keys and five numeric
ZVEI, CCIR or EEA tones, including repeats. It stores `decoded.digits` in
messages even if there is no speech. These readings have no checksum. Keep
them private and expect occasional mistakes. Tests use invented tones only.

The same command reads single-block MDC1200 and FleetSync calls at 1,200
symbols per second. It checks the CRC and parity before storing the fields.
MDC1200 reports the operation, argument and unit. FleetSync reports the flags,
fleet and source and destination numbers when present. Extended fleet numbers and
double MDC1200 packets are not supported. The sweep reports only a frame count,
never the numbers. Tests use synthetic bursts with good and damaged checksums.

The call fields include the file start, carrier onset, duration, input level in
dBFS and any recognised `ctcss_hz` or `dcs_code`. DCS has no start marker.
The same repeating bits can describe more than one code and polarity.
`inverted` applies to the selected code. `alternatives` lists the other valid
readings with their own polarity. Sort by `snr_db` to find poor
audio. This estimates signal to noise after demodulation and before de-emphasis,
using a nearby noise band or the opposite sideband. Adjacent signals can lower it.
For long calls the reader reports the strongest qualifying four-second window,
including any access tone found there. It keeps one gain and one file per call.
Memory use stays bounded. Allow scratch space for filtered samples and a mono
WAV, about 1.04 GB per hour of broadcast FM or 173 MB per hour of narrow audio.

## Make a second copy for listening

After an export, you can reduce noise on analogue voice MP3s. For example,
`call.mp3` gains a neighbour called `call.listening.mp3`. The reports, database
and speech recogniser keep using the original. Compare the two if a word
sounds doubtful. Noise reduction can also hide speech.

Install the optional software in a separate environment. Only the fetch step
contacts the model host. It prints the [Ceva DPDFNet2 licence](https://huggingface.co/Ceva-IP/DPDFNet)
(Apache 2.0) and checks the 10.2 MB download against a pinned SHA-256.
The weights stay outside the installation.

```sh
uv venv --python 3.12 .venv-listening
uv pip install --python .venv-listening/bin/python dpdfnet==0.6.0 soundfile==0.14.0
model=models/dpdfnet2_8khz.onnx
airsweeper listen enhance --fetch --model "$model"
airsweeper listen enhance --out calls --model "$model" --python .venv-listening/bin/python
```

For a database export replace `--out calls` with `--database calls/listen.db`.
Run this on your own trusted exports. It checks the model again, reads one
call at a time and limits attenuation to 12 dB. It skips existing copies,
broadcast FM, digital modes and encrypted calls. If you replace an original,
remove its old listening copy before running the command again. For sealed shared
results, use the [viewer's cleaned copies](viewer/files.md#cleaned-copies)
instead of writing beside the originals. For existing page exports, see
[older commands](viewer/replacing-old-pages.md#older-commands).

## Read NXDN Type C control messages

Use `--mode nxdn-data --database calls/listen.db --save-data` on the control
frequency. The reader checks outbound common access frames at 2,400 or 4,800
symbols per second. Single messages can report voice assignments, site and
neighbour information, control channel numbers and registration responses or
commands. The channel numbers assume logical channel addressing, not direct
frequency assignment. Tests use invented frames and damaged checksums.

On traffic channels the same `nxdn-data` mode also reports checked idle and
transmission release messages as `idle` and `tx-release`. These rows describe
signalling and carry no sender or receiver fields. Tests use invented frames
and local replay of recorded signals.

## Keep a digital squelch code without speech

Run `airsweeper listen 440 --mode dcs --database calls/listen.db --save-data`.
This stores signalling alone, even where squelch rejects the audio. Each run
needs four matching 23-bit words out of five and a valid Golay check. The
reader measures the bit rate and frequency offset. A continuous code has no
start marker. Other rotations or the opposite polarity can represent the
same waveform. The row keeps alternative readings alongside the preferred
three-digit octal code. No station identity can be inferred from that code.

## Read DMR voice and data together

Use `airsweeper listen 440 --mode dmr --database calls/listen.db --save-data`
to save MP3s and checked messages from the same channel. The call row
includes the slot, source, destination, colour code and group flag where
available. A checked link can fill gaps in the voice reader’s identifiers
when the slot or both identifiers match and the transmission has one matching
call. Conflicting matches leave the missing fields unknown. Omit `--save-data`
to keep only the call records and audio.

The reader recognises Hytera group voice calls in both full and embedded link control.
Tests used real and synthetic calls. Synthetic calls also checked that a privacy header
or an embedded privacy indication overrides clear service options.

Both `dmr` and `auto` save audio when a recording starts mid-call and no
link control passes its check. A checked encryption indication for the call
takes precedence over a clear link, in either order. It can come from the
service options in a voice header, embedded link or terminator, a privacy
header, or the decoder’s per-call encryption indication. Checked bursts must
match one call on the same channel by time, slot, colour code and available
source and destination identifiers. Embedded indications use the time of
the burst that carried them. The reader allows
120 ms either side of the estimated audio interval. If no call matches or
several do, the indication gets its own metadata row and the audio is kept.
An untimed decoder event needs a known source and destination and one
matching WAV. The reader also checks the event’s slot and colour code
where available.

In burst F, the EMB field with PI set and LCSS zero signals a single Reverse
Channel fragment (ETSI TS 102 361-1 V2.6.1, clauses 9.3.2 and 6). It does not
indicate encryption or replace the checked link from bursts B through E.
The reader keeps the older, conservative interpretation of an exact indication
on those link fragments. A privacy header, a protected link or the decoder’s
own encryption indication still withholds the audio.

The DMR call field `privacy_evidence` names the checked link, indication or
copy that decided the verdict. A complete voice superframe can carry a
checked link after late entry. The privacy header is optional, so its absence
alone leaves the state unknown. The harvest can also confirm clear from a
directly overlapping copy with matching parties, slot and colour. Another
transmission in the same conversation cannot settle it.

## Read DMR data without exporting voice

For recordings you may decode, run
`airsweeper listen 440 --mode dmr-data --database calls/listen.db --save-data`.
This mode needs neither a vocoder nor FFmpeg. It timestamps each checked burst
at sync. The reader checks the slot type and CRC before saving control, data
headers and status. One or two wrong bits in the slot code are repaired if the message
then passes its CRC, and `slot_check` says `corrected`. A clear frame in an unknown manufacturer or service format keeps
its raw bytes in `frame_hex` and says why in `undecoded`. A checked packet header
alone gives no assurance about the following data blocks.

The reader follows each slot and colour separately. A complete clear packet
needs a message CRC, plus the serial and CRC of each confirmed block.
Unconfirmed delivery still requires the message CRC. It omits the per-block
serial and CRC-9. The checked blocks stay in `blocks_hex`. Short data can carry text, binary
data or a status code. The reader also recognises IPv4 endpoints, LRRP,
UDT NMEA, LIP and Hytera positions, with speed, course and time where the radio
sends them.

`payload_state` tells what became of each packet: `complete`, `incomplete` or
`encrypted`. An incomplete one gives `payload_reason` and `blocks_received`.
Confirmed blocks that passed their own CRC-9 stay in `checked_blocks`. The first
header fixes the time of every later burst. The reader goes back to that time for a
burst whose sync or slot code was damaged, and reads rate 3/4 blocks again from the
symbol levels. A sender’s retry within 15 seconds can fill the gaps of a confirmed
packet heard in the same cut. The message CRC decides in every case.

An extended header can follow the first one. If it signals encryption, the row keeps
the radios, block count, algorithm and key number, and no content. Motorola’s other
extended header (MNIS) names an application in place of an IP header. Its message CRC
starts at the fourth octet of that header. The open decoders do not describe this. It was
measured on real packets in one recording and then confirmed on others. ARS over
MNIS, LRRP requests, one response with block flags and the encryption headers were
checked on real recordings. Location reports, text, Hytera formats, LIP over UDP and
joined retries have only been tested on made-up transmissions, as have all three coding
rates in both delivery modes.

LRRP reports are read whether they answer one request, follow a trigger or come
unasked. They can arrive over IP, compressed UDP or MNIS. The reader takes the place,
accuracy, altitude, time, horizontal and vertical speed, and heading. A response packet
keeps its block flags as sent.

When the voice and packet readers both find the same position in one transmission, the
database keeps the packet reader’s row, because it names the radio. Two packet rows from
neighbouring channels are one report only if their time, colour code, slot, radios,
request and content all agree. In doubt both rows stay. The same place reported again
at another time is a new row.

The reader also handles selected Tier III and Connect Plus grants, registration,
status, call alerts, radio checks, Hytera XPT activity and UDP text services.
It keeps the network indices in compressed IP headers. Their local mappings
are unknown. An address hash never identifies a radio.

The reader checks four consecutive common announcement channel (CACH)
fragments, their product code and CRC-8 before saving short link control.
These messages span both slots. They identify the network and site for
Connect Plus and Tier III, the site and rest slot for Capacity Plus, or the
free and priority repeaters for Hytera XPT. An incomplete sequence yields
no short link row. Tier III site numbers are the transmitted values before
any local subdivision into registration areas. Adjacent site broadcasts
carry a separate neighbour identity, channel and priorities. Capacity Plus
status lists active groups by logical slot. Linked Capacity Plus wide-area
calls carry a rest slot, group and sending radio. The reader does not tune
to another channel.

The layouts follow [ETSI TS 102 361-1](https://www.etsi.org/deliver/etsi_ts/102300_102399/10236101/02.06.01_60/ts_10236101v020601p.pdf)
and [TS 102 361-4](https://www.etsi.org/deliver/etsi_ts/102300_102399/10236104/01.09.01_60/ts_10236104v010901p.pdf).
For vendor fields see [SDRTrunk’s short link readers](https://github.com/DSheirer/sdrtrunk/tree/master/src/main/java/io/github/dsheirer/module/decode/dmr/message/data/lc/shorty)
and [DSD-FME’s control reader](https://github.com/lwvmobile/dsd-fme/blob/audio_work/src/dmr_csbk.c).

For embedded positions and talker aliases, include the preceding clear call
link control in the cut. The reader validates four embedded signalling words,
the product code and the link control sum. A gap or privacy indication stops
assembly. Tests use generated calls. A slot or party absent from the signalling
is null.

A base station with nothing to send fills both slots with a fixed idle message. The
reader saves one row of type `idle` for each stretch of at least a second, with the
colour code and the time on air in `duration_s`. Every idle burst must pass its slot
code and product code and hold the exact message of the standard. The message has no
CRC, so it does not count in the CRC totals. If one slot is busy there is no idle row.

Some Motorola systems change the check of their signalling to keep other radios out. It then also
covers a secret access word. The message stays in clear, and one reserved bit marks the block. The
reader tries this form only on a marked block that fails the standard check, and only with the
vendor’s default word, which [DSD-FME](https://github.com/lwvmobile/dsd-fme/blob/audio_work/src/crypt-md5.c)
publishes. It covers control blocks, data headers, privacy headers, voice headers and terminators.
Such a row has `access_restricted`. This is not encryption, which is still read from the message
itself. Embedded link control, multi-block control headers and confirmed data blocks of this form
are not read, as neither DSD-FME nor US patent 8,914,699 B2 confirms their check. The data,
privacy and voice headers have only been tested on made-up transmissions.

On a system with a word of its own, a voice link header or CSBK with zero BPTC(196,96) errors is
unpacked without the word and marked `access_restricted`. The received check bytes stay with the
decoded frame. Other blocks with a non-default word still fail their check unless the word is in
the keyring. Clear signals with failures only point to this. Weak signals fail now and then and
pass in between. If you run that system, or may test it, and you were given its word, put the
word in a keyring. With a non-default keyring configured, `dsd-fme` also receives `-F` so it can
relax DMR RAS checks for the repeater. Weak obfuscation and voice scramblers, including DMR Basic
Privacy, NXDN 15-bit LFSR, M17 LFSR and the dPMR 15-bit scrambler, are marked `obfuscated` or
`scrambled` with `encrypted=false`, and their audio and decoded fields are retained.

### Unverified data announcements

Where a system uses a custom access word or a signalling CRC fails, the reader still keeps
corroborated `data preamble` and IP `packet header` announcements as failed partial rows
(`partial_decode` with `reason="check_failed"` and `passed=false`). Every kept burst must pass its
sync, slot code and BPTC(196,96) product code with zero bit errors, carry either clear reserved
bits or Motorola’s restricted-access mark (`R(2)=1`, stored as `access_restricted`), and match an
adjacent repeat, preamble countdown or following header on the same slot and colour.

Announcement fields (`type`, `slot`, `colour`, `group`, `blocks`, plus `packet_format`, `sap`
and `access_restricted` where set) are kept, with the clear block bytes in `bytes` and
`bytes_hex` inside the isolated partial row. Radio addresses and the data blocks that follow are
never unpacked, and no party, link, position, measurement or alert comes from such a row. Checked
bursts always take precedence over partial rows. `listen_dmr.announcement_candidates` runs this
check on its own, and `listen_dmr.read(..., partial_announcements=False)` turns it off.

Private data reads also keep failed AX.25, rtl_433, paging and trunked DMR, TETRA, P25 and NXDN
blocks as isolated `partial_decode` rows. Their `decoded` payload may include clear `text`,
`readings`, `callsigns`, `bytes` and `*_hex` fields, but never becomes a checked message, text
index, party, position or measurement. A nested `frame_hex` is rejected; only the top-level
`decoded.frame_hex` of the partial row may hold the clear frame for replay.

Verified BLE, 802.15.4, DECT, ERMES, Wize, MSF/DCF77/TDF162 and DGPS frames carry `certainty=decoded`
when the recording-level noise bound stays below one false pass in a million. A short or noisy
recording that cannot meet the bound keeps `certainty=measured`.

### Use your own access words

The keyring is for systems you run or may test. Read [law and privacy](law-and-privacy.md) first.
It is a private file that holds the words you were given, at most 16 of them. airsweeper does not
make up, import, search for or suggest words. The words below are invented.

```toml
salt = "<64 hexadecimal digits of your own, from: openssl rand -hex 32>"

[[access]]
label = "lab repeater"          # shown with results
word = "Example-word_1"         # as typed into the radio programming software
range_mhz = [439.0, 440.0]      # optional: try it only on these frequencies

[[access]]
label = "site two"
value = "0123456789abcd"        # or the 56-bit value, 14 hexadecimal digits
network = 12                    # optional: use it only where this network number is named
```

A label is shown with results, so it may not hold the salt or any entry's word or value.
A word has 6 to 24 characters from `A-Z a-z 0-9 $ # _ -`. Make the file yours alone with
`chmod 600`. It must not be a link. Then name it in `config.toml`:

```toml
[dmr]
keyring_file = "/home/me/dmr-keyring.toml"
```

The same setting serves `listen` and `harvest`. A shared harvest node has no `config.toml`, so
give it the environment variable `AIRSWEEPER_DMR_KEYRING` with the path of its own copy, for
example under `env` in the node settings. Jobs carry neither words nor paths. Nodes and the machine
that merges their results need the same words and salt, or their reader builds differ.

A result read with a keyring is marked with a keyed digest of it, never with a word or a label. A
machine whose keyring is missing or different will not judge such a result:

- `harvest`, also when it resumes, stops and says so. So does a machine with a keyring over results
  made without one.
- [`harvest.move`](operations.md#publish-or-go-back) does the same before it queues anything. It
  reads `AIRSWEEPER_DMR_KEYRING` from its own environment, not from the node settings. Naming the
  reader with `--rerun` or `--keep` makes the decision yours.
- `backfill --apply` will not replace marked results. `--replace-keyring-results` replays anyway,
  and rows that only the earlier keyring could open are then removed. It adds a keyring to results
  made without one without that flag.
- `harvest.cluster run` reads the keyring once as it starts, and stops before it claims a recording
  if the file is faulty.

`listen --database` does not stop: reading an input again without the file, or with another one,
replaces its rows, so rows only the earlier keyring could open are removed.

`airsweeper doctor` says how many entries it read, or what is wrong, without showing them.
The live radio service plays analogue audio only, so it does not use the keyring.

On each recording or cut, and each colour code, an entry is used once at least three different
messages pass with it, and they make up at least a tenth of the marked blocks that the default
word did not explain. Only that entry is then used there. A short cut with fewer than three
different messages stays unread. An entry with a `network` needs that number in a checked
message of the same cut.

A row read this way has `access_restricted` and `access_label`, the label you gave. It does not
keep the received check, because that could be used to test a guess at the word. The recording
itself still holds it.

The reader's fingerprint includes a keyed digest of the entries, made with your salt. After a
change, `listen` reads its DMR input again. A harvest database made with other entries refuses a
plain run: use `backfill --reader packet-dmr --apply`, with `--replace-keyring-results` if a keyring
made the old results, or a fresh data folder.

An offline caller can use `listen_dmr.read(iq, rate, "dmr")` on one channel
or cut. It returns rows with offsets in seconds and separate CRC pass and
failure totals. The decoder name and version travel with each row.

## Save paging data

For authorised recordings, use `--mode pocsag` or `--mode flex` with both
`--save-data` and `--database calls/listen.db`. Both readers are built in.
FLEX reads clear single-part text, numeric pages and tone calls in all four
FLEX modes without an external executable. An installed multimon-ng with
FLEX_NEXT also keeps checked long-address and multipart pages. The reader
saves private pages and recipient addresses in SQLite without printing them.

A checked POCSAG address word or FLEX frame gives the time. When a page
cannot be placed unambiguously, `time_basis=range` marks the start of the
examined cut and `time_window_s` gives its length. Long inputs need temporary
space for two PCM streams (about 320 MB per hour per channel). The reader
compares a fixed clock with one fitted to the signal for each POCSAG
address slot or FLEX phase. Conflicting text may be withheld. A word check
does not guarantee every character. FLEX routing and service fields are
kept separately from text.

The POCSAG reader accepts a one-bit repair on an address or an idle word.
It allows two-bit repairs only in message data. If the end is unclear, a batch
fails, sync spacing changes or the recording stops mid-page, the reader keeps
only the checked recipient in a marked partial row. In FLEX, an unreadable
word leaves blanks in its own page without discarding separate checked pages
in the phase. The results are private and [not searchable as checked text or
identities](designs/architecture.md#optional-private-search). A POCSAG sync word can have
one or two wrong bits only one batch either side of an exact sync.

Some transmitters fill spare slots with the same address word. The reader and
detector treat three or more consecutive copies in one batch as idle unless
message data follows in that batch. This can hide a run of identical tone
calls across frames. A single high address or a pair of tone calls still counts.

A FLEX system with nothing to send can stop each frame after its first block.
The reader gives such a frame as `type=idle`, with its cycle and frame number and no
address. It checks the sync word, the frame information and the block information word of every
phase, so it needs 0.3 s of signal and not a whole frame. A frame that announces an address
but cannot be read stays unread.

## Read amateur transmissions

Choose one mode for an authorised recording. For example, run
`airsweeper listen 145.500 --mode cw-fm --database calls/listen.db --out calls --save-data`.
Use the USB dial frequency for weak signals. Their slots need the recording's UTC start.
For fldigi, tune to the centre of the signal. The reader moves it to 1500 Hz in audio.

See [What decodes what](decoders.md#amateur) for programs, checks and test evidence.
The automatic voice check does not try these modes. Keep the whole signal within the usable recording.

Pictures are private PPM files in the output directory. Keep them with the database.
Each row records the file name, SHA-256 and dimensions. A digest lets you check the
saved file. It cannot tell you whether the picture arrived intact.

For text without a checksum, noise can produce plausible words. Select a mode only when you
have evidence for it.

## Read digital selective calls

Choose `dsc-vhf` or `dsc-mf` for the recorded channel. Saving the results
requires both `--database` and `--save-data`. Treat the database as private:
a checked call can include station numbers and a position. The checks test
the received symbols, not who sent them.

Only synthetic calls have been decoded in tests. A separate check of quiet
real VHF recordings produced no reports. There was no real call to verify.

## Read weather fax

Use `--mode wefax` on a contiguous USB capture that includes the phasing lines.
Give `listen` the frequency 1.9 kHz above the USB dial, not the dial frequency itself.
The command reads IOC 576 charts at 120 lines per minute. Add `--save-data` and
`--database` to save a private PPM and its measured observation. The observation
marks whether the stop tone was found. It does not verify the picture's contents.
This mode is available only in offline `listen`, not in harvest. It has been tested
with invented signals only.

## Reuse the decoder on Linux

For many short transmissions you can avoid loading the same shared libraries for every stretch.
Build the same DSD-FME revision and options you use for the standalone command. Use CMake with
Unix Makefiles and build the `dsd-fme` target first. From an airsweeper checkout, with a C++17
compiler and GNU objcopy installed, give the trusted build directory and a fresh output path.

```sh
just decoder-pool ../dsd-fme/build ../dsd-pool
airsweeper listen 440 --decoder-pool ../dsd-pool --out pooled
```

The build uses the upstream linker command and a copy of its main object. Keep this executable
local. Check the [component terms](https://github.com/m7kni/airsweeper/blob/main/THIRD_PARTY.md)
before building. Each of up to four busy channel threads keeps one parent alive. A fresh child
handles each stretch. Requests that still fail after any automatic retry appear in the normal retry list.
Omit `--decoder-pool` to retry with the standalone decoder. Use separate output folders to compare both runs from scratch.

For `harvest`, rebuild the launcher with this checkout and set
`AIRSWEEPER_HARVEST_DECODER_POOL` to its absolute path in the worker environment.
Leave it unset for standalone decoding. Each recording shares one parent across
its digital voice windows. The first job starts it and the scan closes it even on failure.

Match the build to your installed reader. Harvest passes `dsd-fme` or `dsd-fme-neo`
as the program name. This does not change the linked vocoder. Older launchers reject
`dsd-fme-neo` and cannot distinguish a signal from a launch failure. The new launcher
reports a signal as 128 plus its number and a launch failure as 125. `listen` still
sends the original name for compatibility. Neither command falls back to standalone
execution after a pool error.

## What it reads

Run `airsweeper listen modes` for the names accepted by `--mode`, grouped by family.
See [What decodes what](decoders.md) for which programs they use, what each reader
saves and how it was tested. A [sweep detector](detectors.md) can recognise a waveform
without reading a message.

Use one-channel SigMF at 12 kS/s to 1 GS/s with a frequency and start time. Keep the data beside its metadata. The reader follows links and accepts plain or zstd-compressed `ci8`, `cu8`, `ci16_le` and `cf32_le`. The `listen.sqlite` index in the data folder caches folder listings and recording headers. You can remove it between runs.

The reader prefers a narrow recording that covers the whole requested interval. It takes simultaneous channels from one transform of each block. For the largest recording, allow eight scratch bytes per channel sample plus decoder files. That is 384 kB/s at 48 kS/s, 1.92 MB/s for broadcast FM and 64 MB/s at 8 MS/s for television.

A visit longer than 60 seconds is saved as several files that [fit together without a missing sample](operations.md#join-a-long-recording). `listen` reads such files as one stream, so a message or call that starts in one file and ends in the next comes out whole and once. A result names the file that holds its first sample and the offset in that file. A reader that only knows its input window names the first file and gives the length of the window. To limit memory, a stream ends at the last whole file within 28.8 million channel samples: ten minutes at 48 kS/s, two minutes for broadcast FM, and one file at a time for Iridium. Files without the link, or with a break between them, are read on their own.

The default `--mode auto` checks sync before running a decoder. To restrict the check, choose `dmr`, `dpmr`, `nxdn48`, `nxdn96`, `p25-1`, `p25-2`, `ysf`, `dstar`, `m17`, `x2-tdma` or `aprs`. A short fragment may have too few sync words. For trunked systems you need recordings of the voice channels. A control channel alone cannot supply audio. Phase 2 decoding can also require system parameters unavailable in a voice cut.

## What it saves

The filenames and reports below apply to exports without `--database`. Database exports use stable audio names and store the results in SQLite.

- The `encrypted` field in JSON is `true` for encrypted calls, `false` for calls explicitly signalled as clear and `null` when encryption was not stated. CSV leaves the last case blank. Encrypted calls keep their metadata with status `encrypted-skip` and no audio file.
- Other calls get audio, including calls with no encryption information. Their MP3s are eligible for transcription and search as usual. Each file is named with UTC time, frequency in Hz, format, slot, destination, source and a sequence number. A missing slot is shown as `s0`.
- `calls.csv` and `calls.jsonl` list calls, including those skipped for encryption. The level is received power in dB relative to full scale. The code field can hold a colour code, RAN, NAC or CAN. Unknown fields are left empty. Decoders may report zero for an unknown address.
- `positions.jsonl` and `positions.geojson` contain only reports that pass a frame or message check. The reader understands plain, compressed and Mic-E APRS positions, live objects and items, D-PRS, M17 GNSS, YSF GPS, DMR location link control and LRRP. It ignores unsupported fields and unchecked location logs.

Times use the recording clock and sample offsets. The first onset is estimated from the received envelope to a millisecond. When the format changes without a gap, the two decoders share the samples around the change. The new call is timed from its first recognised sync. When a recording starts during a call, the earliest possible time is the first sample. The dsd-fme journal uses the computer clock and supplies no sample offsets. For successive calls with no detectable gap on one slot, the reader estimates the next start from the preceding audio length. Location reports from decoder logs use the transmission onset. Audio length can differ from time on air if frames were lost.

Temporary channels, logs and WAVs are removed on exit. After a forced kill, the next run clears abandoned scratch in the same output folder. Voice tools are checked up front. Data readers can report missing tools later.

A DMR voice timeout triggers one retry in fresh scratch, including in automatic mode and harvest. Partial results are discarded. This applies to both standalone and pooled decoding. Other pool failures get no automatic retry.

A failed stretch gets a `failed` row without diagnostic text. The command continues and returns a non-zero status. Missing samples, damaged recordings and unreadable headers also get a failed row. A wider recording can still cover a broken narrow one. Repair the input and rerun to replace the failed row.

## Continue an export

The command creates a private output folder. If you supply an existing folder, only its owner may have access. The command leaves its permissions alone.

Keep the private `.listen.jsonl` checkpoint with the reports. It includes sensitive data such as positions. Database exports keep checkpoints in SQLite. Repeat the command to retry failures and skip completed stretches, including silent channels. You can add recordings or frequencies. When a new file continues a stream, the stream is read again and takes the place of its earlier results. Changing inputs, time limits, mode or format can export a call twice. Start a new folder if the checkpoint is missing.

Synthetic tests cover sync for all listed voice modes, output handling and the M17 audio path. The DMR timeout retry is tested with a synthetic channel and a simulated voice reader. The optional FreeDV test exercises the Codec2 modem separately. The explicit `freedv-rade` mode reports modem output counts, not speech.

## Keep results in a private database

For SQLite, choose a private output folder on a local disk and use MP3. The store keeps call rows and restart checkpoints. Add `--save-data` to keep checked positions and messages. The existing `--data` flag chooses the input data folder. Use [conversation search](#search-and-play-conversations) to read the store locally.

```sh
airsweeper listen 440 --out calls --database calls/listen.db
airsweeper listen 440 --out calls --database calls/listen.db --save-data --mode mpt
airsweeper listen import old-results --database calls/listen.db --save-data
airsweeper listen query --kind calls --mhz 440 --limit 10
airsweeper listen query --protocol mpt --format csv --output frames.csv
airsweeper listen query --kind positions --format geojson --output fixes.geojson
```

To take a snapshot while the store is in use, use SQLite’s `.backup` command in a private folder and close the backup before reading it. Never copy the main file alone from a store in use. The write-ahead log (`listen.db-wal`) can hold committed results that an immutable reader would miss. The reader refuses a non-empty log. Do not delete it. Alternatively, close every connection cleanly and keep the store closed while using it as a snapshot. Keep the folder private (mode `0700`) and the files private (mode `0600`).

Query defaults to JSON lines from `calls/listen.db`. Use `--from` and `--to` for a time range, `--words` for an indexed phrase or `--text` for a substring. Export to a new file. An import reads the named folders and leaves the reports in place. A position needs an explicit passing check, including on import. Older reports without a check need a fresh decode.

The packet modes `mpt` and `telemetry-4fsk` require both storage options. The telemetry reader saves unstuffed octets after checking the HDLC frame. Tests use generated signals.

MPT checks the word after each sync. A checked preceding system word identifies the transmitting system and resolves the direction of requests and invitations. Where direction is unknown the reader keeps both interpretations. An Aloha invitation describes access to the channel. Its `frame_slots` value is zero when no new frame starts. A traffic assignment uses a separate GTC word.

A BCAST row names the setting in `broadcast`. Its `broadcast_system` may differ from the transmitting system. The reader keeps spare bits and shows their possible Band III meanings under `mpt1343`. Use those values only when that profile applies to the network. Reserved and operator-defined broadcasts keep their numeric fields.

### Read VHF aviation messages

Use the private database and data export options together, as in the `mpt` example above. Neither reader needs an external decoder.

`acars` keeps checked blocks including text. It recognises some Q1 times and explicit POS reports. For ground station squitters it omits station details and raw bytes.

`vdl2` keeps checked link addresses and frame details, including XID groups, ISO 8208 headers and supported embedded ACARS reports. These addresses are not verified aircraft identities. Complete clear frames keep their checked bytes in `frame_hex`. Unrecognised or fragmented envelopes and protected applications keep link metadata, not their original bytes.

### Read Iridium broadcasts from saved IQ

Use the `iridium` mode with `--save-data` and a private `--database`. It passes
all available samples in each matching SigMF capture to `iridium-extractor`,
then uses the supplied iridium-toolkit parser. Set `IRIDIUM_PARSER` if the
parser is not in its usual installation. No radio is needed.

```console
airsweeper listen 1624.5 1626.27 --mode iridium --in recordings --out private --save-data --database private/listen.db
```

The MHz arguments select captures whose usable band contains either frequency.
They do not retune or make overlapping cuts. `1624.5` can select a recording
around the earlier broadcast tuning, while `1626.27` can select a recording
covering the Ring Alert channel. For a narrow time-channel recording around
`1626.104167`, give that frequency instead. A single matching anchor is enough
for a wide capture. No path can recover channels outside the saved band.

The database keeps checked broadcast, clear messaging (`IMS`), system info
(`ISY`) and time fields, including the burst frequency when read from the band.
Valid BCH-repaired frames with `fixederrs` above zero are kept. Ring Alerts
are checked positions with `IRA BCH and parity`; voice and private payloads are
not saved. The explicit `iridium-sniffer` mode and the tuned harvest reader
keep their own tuning rules. The coordinator tested the installed decoders on a
private wideband recording. The other checks used invented signals and stand-ins.
This did not verify a real simplex-only recording, harvest or an arm64 build.

### Choose an offline decoder explicitly

These modes need `--save-data` and `--database`. They do not change the ordinary
readers, even when both programs are installed. The harvest does not select them.
Keep the database private. A missing or failed program makes the command fail.

See [offline decoder modes](decoders.md#offline-decoders) for tool names, image coverage
and results. You can [build some optional programs locally](operator-decoders.md).

### Optional offline aviation readers

`airsweeper detectors` shows which optional programs on PATH pass the offline probe.
Supply them separately. They are not in the image. `acarsdec` is GPL-2.0-only.
`dumpvdl2`, `dumphfdl` and `readsb` are GPL-3.0-or-later. Only an explicit mode runs a reader,
never automatic listening or the harvest. No radio or network feed is needed.

```console
airsweeper listen 131.55 --mode acarsdec --data recordings --out private --save-data --database private/listen.db
```

Give the channel frequency in MHz, not the centre of the wide recording.
Use `acarsdec` (f00b4r0 version 4.7 with libsndfile and cJSON) for AM ACARS signal level
and error count, `dumpvdl2` 2.7.0 for VDL Mode 2 burst length or `dumphfdl` 1.7.0 for
bit rate at the published HF data link frequency. For 1090 MHz use `readsb` with file
input and raw output (reference version 3.16.23). It keeps only the downlink format of
DF11, DF17 and DF18 frames with zero CRC remainder. None of these modes saves aircraft
identities, positions or message text. The programs omit rejected frames, so failed
frame counts are unavailable.

`acarsdec` measures the AM envelope after carrier removal. The audio input uses the same
scale in every window, clipping at unit amplitude. Compare levels at the same receiver
gain. They are not calibrated radio power readings.

Times mark the start of a window, not the instant of reception. Windows last up to two
seconds for `readsb` and 30 seconds otherwise. A frame crossing a boundary can be missed.
A failed process fails the stretch. Use the built-in readers for frame timing.
Tests used stand-ins and invented inputs, not installed binaries or hardware.

### Optional offline file adapters

Use `airsweeper listen` with the channel in MHz, the chosen `--mode`, `--save-data` and a private `--database`.
The modes are `dab-cli`, `imet4`, `imet54`, `lms6`, `meisei`, `iridium-sniffer` and `inmarsat-sniffer`.
The last two select the alternative file readers without changing the default satellite readers.
Installing these programs does not enable them in a harvest.

From Python, call `read` with a tuned complex IQ array,
its sample rate in Hz and the mode below. Each result gives the delay in seconds,
the check name or `None`, and the fields. You supply the programs on `PATH`.
The [licence table](https://github.com/m7kni/airsweeper/blob/main/THIRD_PARTY.md)
links to the upstream versions. Tests used invented signals and stand-ins only.

* `airsweeper.listen_dab_cli` uses `welle-cli` 2.7 (GPL-2.0-or-later) for `dab-cli`
  at 2048000 samples per second. It counts services in the first ten seconds at most.
  It selects no programme and returns no labels or audio.
* `airsweeper.listen_sonde_cli` uses the GPL-3.0 radiosonde_auto_rx 1.9.1 programs
  `imet4iq`, `imet54mod`, `lms6Xmod` and `meisei100mod` for `imet4`, `imet54`,
  `lms6` and `meisei` respectively. Supply 48000 samples per second. You can set
  `AUTORX_DIR` to the program directory instead. Reports may contain positions and
  transmitter identifiers. Keep them private.
* `airsweeper.listen_space_sniffers` takes an extra `centre` keyword in Hz.
  For `iridium`, use `centre=1624500000` and 1000000 samples per second.
  `iridium-sniffer` (GPL-3.0-or-later) replaces GNU Radio for broadcast timing.
  Set `IRIDIUM_PARSER` to the iridium-toolkit parser. For `inmarsat-c`, use
  12000 samples per second at 1537100000, 1537700000 or 1541450000 Hz.
  `inmarsat-sniffer` (GPL-3.0-or-later) reports only public SafetyNET service and
  priority. Its output cannot establish that a checksum was present. Do not use
  these measurements for safety decisions.

### Writing results from a recording

The harvest and listen writers share SQLite. Use a stable recording UID or the checksum of the complete input. When neither is known the writer includes the resolved input path. This keeps two recordings with matching clocks and sample counts apart. A move without a checksum can create another recording.

Pass the absolute input sample offset in `sample_offset`. For several events at that sample, assign a stable `event_index` to each. Include `decoder`, `decoder_version`, `width_hz`, `level_db` (dBFS) and `snr_db` when known. An observation may include its modulation, symbol rate, deviation, sync, frame layout, duration and group. A later decode replaces the named reader's results over a half-open sample range in the caller's transaction. Observations remain available for replay.

The writer keeps reader fields under `decoded` and copies typed lists to the top level for search. Each member of `parties` has a string `scheme`, `value` and `role`. Keep leading zeros. Use separate schemes for radio and group identifiers. Use the roles `sender`, `receiver`, `group` and `device`. Each member of `measurements` has a unique `name`, a finite numeric `value` and a `unit`. To link a measurement to a particular party, include its `scheme` and `value` in a `party` object. Leave numbers with unknown units in the original fields.

With both `--database` and `--save-data`, use `--mode ax25` for packet radio, including APRS. Centre 300 baud SSB between the two tones. For 1200 baud Bell 202 and 4800 or 9600 baud scrambled direct FSK, tune to the FM carrier. The `il2p` and `fx25` modes also require the inner AX.25 frame check after Reed–Solomon correction. The private store keeps the addresses, path, control, information and frame bytes without the FCS. An IL2P frame without a valid trailer can still count as a detection.

With private database output and data saving enabled, `navtex` saves complete
checked maritime bulletins and `mains-energy` saves checked myenergi RF frames
with unmasked device readings, serial parties and frame bytes. See [harvest reader selection](operations.md#reader-selection)
for the limits of these readers. Neither mode produces audio.

With private database output and data saving enabled, `dme` measures pulse pairs and `nav-ident` measures repeated Morse identifiers. These are observations, not navigation advice. For `dvbt-tps`, centre an 8 MHz DVB-T multiplex. The reader saves signalling observations, never programme data.

For `lrpt` and `hrpt`, install SatDump (GPL-3.0) and select a compatible pipeline with `SATDUMP_WEATHER` if needed. Without that setting, the reader tries every compatible weather pipeline. These modes and `orbcomm` use the SatDump 2.0 `pipeline` command by default. Set `SATDUMP_PIPELINE_STYLE=direct` for the older syntax. The command saves verified PNGs in the private output folder. An explicit private `SATDUMP_PICTURES` folder still takes precedence. A picture with enough checked transfer frames is published as checked; a picture below that threshold is kept as a measured observation with its image name.

SatDump and gr-satellites sometimes hang. All satellite modes stop a tool after 150 seconds and start it again with the same input, up to six tries (15 minutes) for each tool run. If every try times out, or a tool reports an error, the reading fails unless the Inmarsat-C fallback below recovers it.

For `inmarsat-c`, tune to a known 1,200 symbol/s STD-C broadcast carrier. To reread a
recording already marked complete, use a new private `--out` directory and `--database`
with `--save-data`. An existing checkpoint can reuse the earlier result.

SatDump frames and weak native frames share one STD-C packet parser. The reader keeps checked
bulletin, EGC and non-EGC packets, including SafetyNET text and areas, FleetNET/system/group EGC,
long EGC headers, multi-packet EGC reassembly and `frame_hex`. It joins single-ship packets by
station, logical channel and sequence into one message, links an announcement when both were
recorded, decodes IA5 and ITA2 text and keeps clear headers with `payload_hex` for binary content.
It walks checksum-verified packet boundaries, skips unrelated or unchecked packets and stops at
padding or an invalid length. It never searches inside a packet or rejoins a broken packet chain.
If SatDump is absent or gives no checked output, the built-in reader looks for complete frames
lasting 8.64 seconds, starting at a checked bulletin and continuing across later frames for an
anchored EGC message. Strong SatDump and weak native readings of the same channel produce the same
fields and counts; both are stored as checked messages and searched.

The native fallback reports checked bulletin and packet fields as checked messages, and the
explicit `inmarsat-sniffer` adapter still reports its output as measured observations because its
JSON feed cannot show whether a checksum was present. Do not use either for safety decisions.

For Aero, tune to a known channel and select `inmarsat-aero-600`, `inmarsat-aero-1200`,
`inmarsat-aero-10500` or `inmarsat-aero-8400`, or let a scan name the channel by rate. The reader
needs the file-only SatDump adapter `satframe` on Linux. It keeps every CRC-16-valid signal unit with
`frame_hex`, direction, channel type and aircraft address where sent, joins ACARS, ADS-C and CPDLC
messages, and marks incomplete messages. The 8,400 bit/s C-channel keeps its signalling and call
details; AMBE voice audio is not decoded because the codec licence does not allow redistribution
here.

The coordinator tested the installed fallback on private recordings and independently confirmed the
expected geographic SafetyNET service and priority, with no message output. Synthetic tests also
recovered headers at 1 dB Es/N0. This is not a reception threshold.

The sweep recognises second-generation 406 MHz beacons but reports only the self-test flag. Only the private `beacon-406-sgb` reader unpacks identity and position. First-generation beacons can recover three wrong bits in the first protected word and two in the second when sync is exact. RDS programme codes, alternative FM frequencies and RadioText are never detector facts.

For RDS service data, use `airsweeper listen 100 --mode rds --save-data --database calls/listen.db` with the wanted frequency in MHz. The recording must cover a 200 kHz channel. This mode checks the block sequence before saving the programme identification code (`pi`), programme type (`pty`) and any alternative FM frequencies (`af_khz`). It saves no audio, station name or raw blocks. RadioText stays off unless you list `rds` or its parent `wfm` in `content.store_for`. The same choice applies to `listen.decode_channel` with `mode="rds"` and `content=config.content`. Supply centred FM samples at 240 kHz unless you specify `channel_rate`.

With harvest retention on, `metadata-wfm` and `metadata-rds` save checked service fields,
including the station name (PS) and RadioText by default. The older detector-only
`broadcast-fm` reader records checked programme codes and frequencies without RadioText.
A declared channel alone does not count as a check. In the viewer, include routine
items in Search and open a checked RDS item to see the fields. These paths were tested
on invented groups without programme audio.

Use `aprs` to select APRS alone. With private database output it uses the same packet reader as `ax25`, including direct FM at 9600 baud. It saves senders, recipients, relay paths, messages, weather and telemetry alongside checked positions. The same reports are available inside `il2p` and `fx25`. Loose APRS reports remain positions only, at 1200 baud.

Use `--mode pocsag-512-batch` with the same storage options to recover individual words when a full page is unavailable. Each batch needs at least four uncorrected words with valid BCH and parity, or five if the sync has one error. At least two words must differ. The reader saves their indices and values without guessing missing words.

### Read Mode S and UAT

Use the private database and data export options together. These readers need no external decoder. The tests use invented recordings.

At 1090 MHz, `ads-b` reads direct extended squitters. `mode-s` also reads all-call replies. For a reply carrying a radar code, it needs a clean DF17 or zero-code DF11 with the same aircraft address anywhere in the cut. It does not save the radar code or the raw reply carrying it.

Address parity (AP) matches an address but does not independently check the message. `mode-s` counts an AP reply only after a clean DF17 or zero-code DF11 from that aircraft in the previous 60 seconds. AP replies cannot confirm an address or renew that time limit. They carry no saved identity or raw frame. The first reply gives a count only. A second reply from the same aircraft within 60 seconds can give a matching squawk or an altitude consistent with the time between replies.

An airborne position needs an even and an odd report from the same source within ten seconds of each other in one cut. Neither mode guesses a surface position.

At 978 MHz, `uat` reads aircraft state vectors and FIS-B product headers without interpreting product bodies. Private results keep error-corrected bytes in `frame_hex` for defined aircraft messages and complete uplinks carrying only unsegmented FIS-B. A passing radio check does not make reserved, mixed or invalid application data eligible for replay. Summary harvest and the sweep do not save these bytes.

## Decode a channel in memory

An offline worker can call the same reader with a one-dimensional `complex64` array at 48,000 samples a second, or 240,000 for `broadcast-fm`. Set `cut.start` to the time of the first sample, with its UTC offset. Use a separate cut for each gap. `cut.rate` and `cut.first` describe the original recording. The reader never opens that recording.

```python
from airsweeper.listen import decode_channel

batch = decode_channel(cut, hz, iq, mode="auto", work=stage)
```

This call opts in to private results. Give each job its own private directory with mode `0700`. Use a packet mode explicitly to collect its messages. The batch holds calls, checked positions and messages. Calls have audio files unless encrypted or decoding failed. Their names are relative to `stage`. Move the MP3 files into the private output folder before passing `vars(batch)` to `airsweeper.listen_store.save_batch`. The caller owns publication and cleanup. Audio names are stable by default for database retries. Set `database=False` for the descriptive names used by loose reports. Neither choice writes to SQLite by itself.

For a failed stretch, `batch.retry` holds sample offsets from the start of the channel at its input rate. Pass the same samples with `previous=batch` to retry. Keep earlier successes and replace the failed rows with the new results. Use `upgrade=True` with a previous batch to collect checked data for completed calls without publishing more audio. Tests use generated channels, a simulated voice reader and the SQLite writer.

## Search and play conversations

The private store groups calls after a successful listen, import, harvest or backfill. It uses call identifiers where available, then addressing, channel access and timing. One transmission that was read at several tunings of a recording counts once: the best reading is the call, and the others are its copies. A group without a network reference is an estimate. Grouping does not run the decoders again. An earlier call added later can change a conversation's identifier.

To inspect the groups, write JSON lines to a new private file. To rebuild them or examine and change the pause limits, use:

```sh
airsweeper listen conversations --database calls/listen.db --list --output conversations.jsonl
airsweeper listen conversations --database calls/listen.db --gaps
airsweeper listen conversations --database calls/listen.db --gap dmr=5
```

Pause counts use half-second bins for consecutive calls on the same route, recording and channel. Overlaps and recording boundaries cannot establish silence. Repeat `--gap MODE=SECONDS` to save more limits and regroup. Use `--words PHRASE --output FILE` to find conversations by transcript, or `--play ID --output FILE.mp3` to join the clear clips with FFmpeg. Playback omits duplicate receptions and keeps at most one second of each gap. For a PostgreSQL search copy, use `--dsn-file` to regroup or inspect its separate pause limits.

By default, `--play` reads MP3 clips under the database folder. `listen import` leaves clips in their original folder and records their absolute paths. If you imported `old-results` outside the database folder, add `--audio-root old-results` to `--play`. Choose a folder containing all the clips for that conversation. It replaces the default folder for this command only. Relative clip names start there, but absolute paths do not change.

For browser playback, [load a search copy](#search-a-private-copy), then open **Calls** in the [private viewer](viewer/replacing-old-pages.md#conversations). The built-in web page does not open the private store.

### Combine clear digital voice records

When two receivers recorded the same call, use the `event_key` of the primary transmission
(the row with no `copy_of` in the conversation listing):

```sh
airsweeper listen conversations --database calls/listen.db --vote EVENT_KEY --output voted.mbe
```

This writes private binary records for `airsweeper.listen.frames.records`, not playable audio.
The receivers need aligned clocks and explicit clear calls with saved frame parameters.
For each matching 20 ms frame the command prefers fewer total corrections, then fewer
first-block corrections. It retains the primary timing and does not replace either recording.
Tests use invented parameters and complementary receiver errors, not speech.

### Match control grants to calls

For calls that change frequency between replies, save the checked control messages with
`--save-data` in the same private SQLite store as the voice calls. The recordings need a
common UTC clock. Put the control frequency and its logical channel numbers in a private
JSON file. This invented example maps two DMR Tier III channels to voice frequencies in Hz:

```json
[{"protocol":"dmr-data","control_hz":440000000,"system_id":"demo","channels":{"3":441000000,"5":442000000}}]
```

Enter nominal frequencies in Hz. Each measured control or voice frequency must be within
2,000 Hz of the nearest entry. Keep distinct frequencies more than 4,000 Hz apart so their
ranges cannot overlap. Map each traffic frequency only once per control channel.
Use one entry per control frequency and protocol. Give unrelated systems different names.
For `p25-data`, use the full decimal channel number including the identifier bits. For
`mpt`, map GTC channels to `nfm` calls. Use a new file for the links:

```sh
airsweeper listen conversations --database calls/listen.db --trunk-map plan.json --output links.jsonl
```

A clear call needs a grant less than two seconds old on the matching channel and slot.
Repeated copies of the same assignment count once. Conflicting assignments leave the call
unlinked. Digital group calls must agree with the granted destination.

For MPT 1327, the carrier can come up before the grant. When the recording includes a
carrier onset, matching uses that onset instead of the start of the audio clip and allows
the grant to follow by up to 80 ms. Replies must use the same pair of ordinary addresses.
The usual pause and access checks still apply.
Each JSON line links a voice `event_key` to the mapped `system_id` and the estimated
`call_id` (the conversation key). Keep the links private. Regroup with the map again after
an import or another rebuild: the store keeps the grouping, not the map or inferred identifiers.
Automated tests use synthetic control signals and invented voice events. A separate check
on private recordings matched MPT 1327 grants to clear analogue calls.

## Transcribe calls locally

Transcription reads MP3s from an existing private SQLite store. It excludes calls marked encrypted, but can transcribe calls whose encryption state was not stated. Transcripts can contain sensitive speech and can be wrong. Keep the database private and check the words against the audio.

For a CPU-only English profile, install `airsweeper[speech]` and FFmpeg. Obtain a local Parakeet TDT integer export with `encoder.int8.onnx`, `decoder.int8.onnx`, `joiner.int8.onnx` and `tokens.txt` in one directory. The command does not download the model. Save a private `speech.toml`:

```toml
[speech]
backend = "parakeet"
directory = "/opt/speech/parakeet"
version = "v3-int8"
```

```sh
airsweeper listen transcribe --database calls/listen.db --config speech.toml
airsweeper listen transcribe --database calls/listen.db --config speech.toml --watch
```

The first command processes pending calls and exits. The watcher checks every 15 seconds. `--call ID` retries one call and cannot be combined with `--watch`. The CPU profile compares two readings at different speeds and withholds uncertain text. It records the result, model version and timed segments in `call_transcripts`.

For all SQLite profiles, the watcher waits at least 60 seconds after the first temporary failure and 120 seconds after the second. Automatic search readings have a separate retry budget for each model. It adds up to 14 seconds to each delay and retries on the next poll. Restarting clears the delay but not the limit of three attempts. Invalid audio and HTTP responses 400, 413, 415 and 422 stop automatic retries immediately. After a repair, retry the individual call. Replacing the audio or changing the model version permits fresh attempts.

An alternative uses a local OpenAI-compatible transcription server. Set `endpoint`, `model`, `version`, `verifier` and `verifier_version` under `[speech]`. The two model names must differ. The endpoint must be numeric loopback HTTP with a port and path. Both readings must agree before text is accepted. Watching this profile also requires `[gpu]` with a shared `lock` path and `nvidia-smi`; the worker defers when the card has less than 6144 MiB free.

For automatic search readings, use `python`, `directory`, `version` and optional `batch_size` under `[speech]`, plus `[speech.airband]` with `endpoint`, `model` and `version`, and `[gpu]` with `lock`. The default batch size is 24, with a maximum of 32. The separate Python 3.12 GPU environment and pinned dependencies are listed in [the batch worker](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/cohere_batch.py). Cohere reads every eligible call and the local airband server also reads `airband-am` and `military-am` by default. These readings are not verified. Each model and version has its own row in `automatic_transcripts`; change the version when weights change. Search shows their model names and warns that the text may contain mistakes. Search sync copies each model's reading with its state and settings, and joins them into one searchable text per call, marked as automatic; the optional embedding sender can read individual transcripts when you enable speech.

For a verified GPU profile, use `python`, `directory`, `version`, `parakeet` and `verifier_version` under `[speech]`, plus the GPU `lock`. Install the `speech` extra for the CPU verifier. This profile compares two Cohere readings with Parakeet and withholds text unless `minimum` is set above zero and at most one. Measure that threshold on labelled local calls before relying on it. The default batch size is 16, with a maximum of 32. All windows must pass verification.

For local models, set `speech.ten_vad` to a local TEN VAD ONNX file and install the `speech` extra in the listener. On calls longer than 30 seconds the reader looks for pauses and shares two seconds between windows. Without the model or a suitable pause, it keeps the overlap and uses full windows. HTTP servers still receive the original MP3. No reader uses enhanced listening copies. Change the automatic model version after changing the window settings.

After grouping, the worker can label speakers from radio sources. To compare anonymous voices, install a local Sherpa ONNX speaker model and set `model`, `version` and `threshold` in `[speakers]`. The default threshold is `0.55`; allowed values are `0.35` to `1`. Add `ten_vad` with a local TEN VAD model path to strip non-speech before comparison. Without it, the worker compares the whole recording, including any squelch tail. A short or ambiguous voice can remain unlabelled. The SQLite worker discards acoustic vectors after each conversation. Tests use non-speech stand-ins, not real voices.

To inspect a grouped call with a transcript, run `airsweeper listen transcribe --database calls.db --config speech.toml --speaker-turns 1` with its call number. This reads only the speaker settings. It recomputes turns in conversation order without running transcription or writing the database. The JSON array gives anonymous labels and sample ranges at 16 kHz from the start of the original call. The end is exclusive. Null bounds mean the whole call. A mixed call has no single saved speaker label.

To stop voice comparison, set `enabled = false` in `[speakers]`, or exclude frequencies or protocols. Restart the watcher after changing settings. Radio source labels and original recordings are unaffected. These settings do not stop transcription.

The transcription settings file is separate from the sweep configuration. Choose one profile; settings without a default are required by that profile.

| Setting | Default | Meaning |
| --- | --- | --- |
| `speech.backend` | inferred from the other settings | Choose `parakeet` (CPU), `http` (local server), `cohere` (verified GPU), `automatic` (unverified search), `openvino` or `nvidia` (grouped replica). Existing files need no change. Naming the same profile does not reprocess completed calls. |
| `speech.directory` | required for CUDA and Parakeet | Local model directory for Parakeet or Cohere. |
| `speech.ten_vad` | unset | Local TEN VAD model for pause detection on long calls. |
| `speech.word_timestamps` | `false` | Request native Cohere word times from a compatible local model. |
| `speech.version` | required for SQLite | Operator-supplied model version. |
| `speech.python` | required for Cohere | Python executable for the GPU worker. |
| `speech.parakeet` | required for verified Cohere | Local Parakeet verifier directory. |
| `speech.verifier_version` | required for verified Cohere or HTTP | Verifier model version. |
| `speech.minimum` | unset | Verified Cohere confidence threshold; unset withholds text. |
| `speech.batch_size` | `16` verified, `24` automatic | Cohere batch size, from 1 to 32. |
| `speech.endpoint` | required for HTTP | Local transcription endpoint. |
| `speech.model` | required for HTTP, `cohere-transcribe-2` for Cohere | First HTTP model name or the Cohere variant, including `cohere-transcribe-2-nano`. |
| `speech.verifier` | required for HTTP | Independent verifier model name. |
| `speech.airband.endpoint` | required for automatic | Local airband transcription endpoint. |
| `speech.airband.model` | required for automatic | Airband model name. |
| `speech.airband.prompt` | unset | Optional vocabulary hint for the local server, only for `speech.airband.protocols`. Change the specialist version if you change the hint. |
| `speech.airband.version` | required for automatic | Airband model version. |
| `speech.airband.protocols` | `["airband-am", "military-am"]` | Protocols sent to the airband model. |
| `gpu.lock` | unset | Shared lock path; required for CUDA and the HTTP watcher. |
| `speakers.model` | `""` | Optional local speaker model path. |
| `speakers.ten_vad` | `""` | Optional local TEN VAD ONNX path. Increment `speakers.version` if you replace weights in place. |
| `speakers.enabled` | `true` | Allow anonymous comparison when a speaker model is configured. |
| `speakers.exclude_hz` | `[]` | List of exact channel frequencies in integer Hz to exclude. |
| `speakers.exclude_protocols` | `[]` | List of protocols to exclude, such as `["nfm"]`. Case does not matter. |
| `speakers.version` | `"1"` | Speaker model version. |
| `speakers.threshold` | `0.55` | Minimum anonymous speaker match score. |

### Label speakers in the private search database

After the loader has applied `0086_speaker-profiles` and grouped the calls, install the `search` and `speech` extras. Set `model` and `ten_vad` in the transcription settings to local ONNX files. Run this after grouping:

```sh
airsweeper listen speakers --config speech.toml --dsn-file writer.dsn --root /stored/audio=/mounted/audio
```

Use the private search writer connection file, readable only by its owner. The root maps the audio path in the database to a mounted folder, as for viewer playback. No model is downloaded. Only clear originals of supported types with stored audio enter the pass. The command reports the number of turns written. Rerun it after new calls arrive or settings change.

A missing or unreadable clip does not stop later calls. The command reports counts by error in `errors`, exits non-zero and leaves failed calls pending for the next pass. Model and service failures stop the pass.

Use a 256-dimensional WeSpeaker model. The private pass compares anonymous voices across recordings by default, within the same channel, protocol and model version. A new profile needs at least 2.5 seconds in one TEN VAD speech region. A shorter reply can share a profile from its conversation but cannot create one. Matches are estimates, not proof of identity.

The private conversation API returns `turns` on eligible calls. `GET /api/v1/calls/voices` shows the current policy. Use `POST /api/v1/calls/voices` with `enabled` and an optional `freq_hz` or `protocol` to change the policy. Switching off hides stored profiles and stops matching. The configuration file and viewer policy must both allow comparison. File changes take effect on the next pass.

To name a profile, post its `profile` and `name`. To delete one, post `purge` set to `profile` and its `profile` identifier. Use `purge` set to `channel` with `freq_hz` for a frequency, or `purge` set to `all` on its own for the whole database.

Deletion removes the stored voiceprints and their names. It keeps recordings and anonymous turn labels. The database remembers only the recording and time range of each deleted match. Voice matching stops for the whole call, including a shared call, even if a later pass finds different boundaries. Other calls can still match the remaining speakers. Playback, transcripts and search are unchanged. New calls can create new profiles unless you switch comparison off. Names, acoustic vectors and timed turns stay out of search documents, catalogues and exports. Protect full database backups as private data.

For a viewer with separate [database roles](viewer/deploy.md#create-the-database-roles), grant these additional rights after the loader migration. Neither viewer role needs to read the acoustic vector column.

```sql
REVOKE SELECT ON radio.voice_profile, radio.voice_source FROM viewer_read, viewer_edit;
GRANT SELECT ON radio.voice_policy, radio.voice_turn, radio.voice_forgotten TO viewer_read, viewer_edit;
GRANT SELECT (id, freq_hz, protocol, name) ON radio.voice_profile TO viewer_read, viewer_edit;
GRANT UPDATE (name), DELETE ON radio.voice_profile TO viewer_edit;
GRANT UPDATE (revision, enabled, exclude_hz, exclude_protocols) ON radio.voice_policy TO viewer_edit;
```

### Transcribe a grouped search copy on Intel or NVIDIA graphics

Install the `openvino` extra for the job and FFmpeg for the original MP3s. The
model process needs its own Python 3.12. For Intel, use the pins in
[`openvino_speech.py`](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/listen/openvino_speech.py).
Expose one discrete Intel GPU. Under the model directory put the
[INT8 Cohere conversion](https://huggingface.co/chadouming/cohere-transcribe-2.0-int8-ov/tree/e5a131989f2d1f2a80e09fb50d0092c1d5ec7f75)
in `cohere` and the OpenVINO GenAI INT8 export of the
[ATC fine-tune](https://huggingface.co/jacktol/whisper-large-v3-finetuned-for-ATC/tree/d82c726fc7021239f28988126005285ee91c338e)
in `atc`. The worker runs offline.

For NVIDIA, expose one card with native BF16 support and use the pins in
[`cohere_batch.py`](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/cohere_batch.py).
Set `backend = "nvidia"` in the example below. Use the original Cohere weights
and processor, not the Intel conversion. NVIDIA leaves airband and military AM
waiting for an Intel worker.

For either backend, `speech.model` selects `cohere-transcribe-2` (default)
or `cohere-transcribe-2-nano`. Put the matching files in `cohere` or
`cohere-nano` under the model directory. The OpenVINO reader expects an
encoder and decoder with stacked caches and static layer,
head and head-width dimensions. The two models keep separate readings.

For word times set `speech.word_timestamps = true` and install torchaudio
matching the worker's Torch build. This needs the alignment tokenizer and,
for OpenVINO, an encoder with the `word_timestamp_logits` output. Text-only
exports cannot produce word times. Use new versions for changed CUDA settings.
The replica resumes existing readings rather than replacing them.

Stop any worker from an older release first. Run one worker per card on one
or more machines with `airsweeper listen transcribe --config speech.toml`
without a SQLite database. Give each worker its own settings file. Use the
same model and search copy, a direct PostgreSQL connection and one or two
mounts for the same audio. Do not use transaction pooling: each claim belongs
to one session. A stopped worker loses its claim after the call timeout plus
30 seconds of database inactivity at most.

```toml
[speech]
backend = "openvino"
dsn_file = "writer.dsn"
root = ["/stored/results=/media/results"]
models = "/models"
python = "/opt/speech/bin/python"
timeout = 180
```

For a read-only comparison use the module command:

```sh
python -m airsweeper.listen.openvino_job --dsn-file writer.dsn \
  --root /stored/results=/media/results --models /models --python /opt/speech/bin/python --check 20
```

Repeat `--root` once for a second audio mount. The check compares existing
readings without writing. Add `--backend nvidia` for CUDA. Remove `--check 20`
to catch up. Add `--watch` to poll every five minutes when idle. Use
`--status` with the private login file alone for counts. Keep grouping the
calls as results arrive. The job processes one reception per group and links
its text to the other copies. Airband and military AM use ATC, the other
eligible calls use Cohere. A call has 180 seconds by default and up to three attempts.
The watcher uses the same delays as the SQLite watcher. A single run retries
without waiting. Invalid audio stops retries until the stored MP3 path changes.
If Intel or NVIDIA rejects unusable text, it keeps the model loaded for the next
call. The same model version does not retry that transmission unless the stored
MP3 path changes. Another registered version can try. A broken reply or timeout
replaces the child and uses the ordinary retry budget. Restarting resumes
unfinished work. Keep the viewer and both workers on a release that understands
text rejections. Older workers still use their ordinary retry budget for them.
Automatic words can be wrong.

An incomplete `--check` exits with an error. Its per-model summary counts
`failures` and shows the reasons that occurred: `missing_audio`, `invalid_audio`,
`rejected_text`, `invalid_response` or `timeout`. It does not list individual calls.

Queue totals are shared across workers. With telemetry
enabled, use the `queue` role from one status command for totals. The
`openvino` and `nvidia` roles report calls completed by each worker since
startup, speed and card memory. Do not add the queue total to worker counts.

#### Run the Intel job in Docker

Use an amd64 Linux host with Docker Compose, one supported discrete Intel GPU
and the [grouped search database](#search-a-private-copy) in Docker. This is
an alternative to installing the job and model environments above. Stop the
previous writer before comparing readings. Run only one watcher on this card.

From the checkout root, build the model tool. Use a trusted directory outside
the checkout, with room for the checkpoints, conversion and temporary files.
The preparation container needs the internet but no audio, GPU or database.
It downloads over 12 GB. Read the model terms before running it:
[Cohere and its processor](https://huggingface.co/CohereLabs/cohere-transcribe-2.0/tree/e7a14c47621a0b2f905fe22e42f601ac0e218201)
and the INT8 conversion above use Apache 2.0. The ATC model above uses MIT.

```sh
export SPEECH_UID=$(id -u) SPEECH_GID=$(id -g)
export SPEECH_MODELS="$HOME/speech-data/intel"
mkdir -p -m 700 "$HOME/speech-data"
docker build -f deploy/speech/Dockerfile --target prepare -t speech-prepare .
docker run --rm --user "$SPEECH_UID:$SPEECH_GID" \
  -v "$HOME/speech-data:/data" speech-prepare prepare /data/intel
docker run --rm --network none --user "$SPEECH_UID:$SPEECH_GID" \
  -v "$SPEECH_MODELS:/models:ro" speech-prepare verify /models
```

The tool checks pinned source checksums before exporting ATC to INT8. Its
`models.json` records licences, revisions and local file checksums. The service
checks these again on start. Protect the receipt like the weights: it detects
accidental changes to the local export, not a malicious replacement of both.
For another export choose a new directory rather than overwriting the old one.

Use a non-root account that can read both audio directories. Set the two prefixes
to the corresponding paths **as stored in the database**. If you have one audio
folder, use an empty readable directory and an unused prefix for the second.

For either worker, copy sealed harvest results with their directory structure
intact. Include each matching `manifest.json` beside its `audio` directory.
Copying just the MP3 files can give `invalid_audio` because the worker cannot
verify them against the manifest.

Set `SPEECH_DSN` to the private search writer file, not the connection string.
Use `host=speech-postgres` in that file for the network alias below. Replace the
example paths, render node and database container name with yours.

```sh
export SPEECH_AUDIO=/mnt/audio SPEECH_OLDER_AUDIO=/mnt/older
export SPEECH_PREFIX=/stored/current SPEECH_OLDER_PREFIX=/stored/older
export SPEECH_DSN="$HOME/speech-data/writer.dsn"
chmod 600 "$SPEECH_DSN"
export SPEECH_RENDER=/dev/dri/renderD128
export SPEECH_RENDER_GID=$(stat -c %g "$SPEECH_RENDER")
speech() { docker compose -p speech -f deploy/speech/compose.yml "$@"; }
speech create speech-intel
docker network connect --alias speech-postgres speech_speech-db <database-container>
speech run --rm speech-intel --status
```

Join only the database to this internal network. If you combine Compose files,
add `speech-db` to the database service's networks with the same alias instead
of using `docker network connect`. Keep its other networks. To build the worker
locally instead of pulling the `speech` tag, set `SPEECH_IMAGE=speech:local`,
export it and run `docker build -f deploy/speech/Dockerfile -t speech:local .`
before `speech create`.

Run the read-only comparison on saved readings. Choose a count from 1 to 200
that you already have. With no saved readings a comparison cannot pass. Use
`--status` first and compare after the first readings are available. Stop the
watcher for a comparison. Check the counts for failures before continuing.

```sh
speech run --rm speech-intel --check 20
speech up -d speech-intel
speech logs --tail 20 speech-intel
speech run --rm speech-intel --status
```

If startup fails, check the render device and its group, access to both audio
folders and ownership of the login file. For a checksum error prepare a fresh
set rather than changing the receipt. The watcher runs at low CPU and idle
disk priority. Replacing the container releases the database lock. A call
interrupted before commit remains eligible. Completed readings stay in the
search database under `openvino-int8-1`.

Before an automatic update, keep the previous image digest and model directory.
To go back, pause the updater, run `speech stop speech-intel`, export
`SPEECH_IMAGE` with the previous image including its digest and restore the
matching `SPEECH_MODELS` path. Repeat the comparison and start commands.
Alternatively leave the container stopped and restart the previous writer.

#### Run the NVIDIA job in Docker

Use an amd64 Linux host with the NVIDIA Container Toolkit, a driver for CUDA
13 and one card with native BF16. The image contains the worker but no Torch,
CUDA libraries or weights. Pull the published image and run its offline check
without a card, mounts or database:

```sh
export SPEECH_NVIDIA_IMAGE=ghcr.io/m7kni/airsweeper:speech-nvidia
docker pull "$SPEECH_NVIDIA_IMAGE"
docker run --rm --network none "$SPEECH_NVIDIA_IMAGE" --smoke
```

Choose one model. The default is Cohere Transcribe 2. For the smaller
[Nano](https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano/tree/d99838e261282b5198596c33d7a106ca66230ff0),
set `SPEECH_NVIDIA_MODEL=cohere-transcribe-2-nano` instead. Both use Apache 2.0.
Use a trusted, private directory on a disk with room for the model, Python
packages and temporary downloads. Do not share it with the Intel job.

```sh
export SPEECH_UID=$(id -u) SPEECH_GID=$(id -g)
export SPEECH_NVIDIA_MODEL=cohere-transcribe-2
export SPEECH_NVIDIA_MODELS="$HOME/speech-data/nvidia"
mkdir -p -m 700 "$SPEECH_NVIDIA_MODELS"
```

Read the NVIDIA software licence agreements and their supplements for the
[CUDA Toolkit](https://docs.nvidia.com/cuda/archive/13.2.2/eula/index.html)
(including the terms shipped with NVSHMEM),
[cuDNN](https://docs.nvidia.com/deeplearning/cudnn/backend/latest/reference/eula.html)
and [cuSPARSELt](https://docs.nvidia.com/cuda/cusparselt/license.html).
Only run this setup command if you accept those terms. It needs internet
access to PyPI and Hugging Face, but no audio, database or card.

```sh
docker run --rm --user "$SPEECH_UID:$SPEECH_GID" \
  -v "$SPEECH_NVIDIA_MODELS:/models" --entrypoint /opt/job/bin/python \
  "$SPEECH_NVIDIA_IMAGE" nvidia_runtime.py --accept-nvidia-licences --model "$SPEECH_NVIDIA_MODEL"
```

Setup checks the pinned hashes, package versions and word alignment before it
makes the set available as `current`. Repeat the command after an interruption.
It checks an existing set without downloading again. Protect the whole directory:
it contains executable code and its local checksum receipt. For a new model,
changed runtime or failed checksum, prepare a new directory. Keep the previous
image and matching directory together for rollback.

Set the two audio directories, stored prefixes and private `SPEECH_DSN` file
as in [the Intel instructions](#run-the-intel-job-in-docker). No render node
is needed. Set `SPEECH_NVIDIA_DEVICE` to the card index if it is not `0`.
To run both workers, include `-f deploy/speech/compose.yml` before the NVIDIA
file in the function below. Join only the database to the internal network
as above after creating the service. Do not connect it twice.

```sh
speech() { docker compose -p speech -f deploy/speech/compose.nvidia.yml "$@"; }
speech create speech-nvidia
# Join the database here if it is not already on speech_speech-db.
speech run --rm speech-nvidia --status
speech run --rm speech-nvidia --check 20 --model "$SPEECH_NVIDIA_MODEL"
speech up -d speech-nvidia
```

The worker reads the setup directory read-only and never installs anything.
Before taking work it checks the runtime and model again, then checks the
card, native BF16 and free memory. Leave space for inference beyond the
weights. For word times, add `--word-timestamps` to the service command.
Airband work waits for an Intel worker. Count the shared queue once with
`--status`, not once per card.

## Search a private copy

Install the optional `search` extra. The database needs PostgreSQL with pg_search, PostGIS and vector. Give the writer a private `radio` schema and permission to create temporary tables. Keep that schema out of the web application's search path. The login file contains one libpq connection string. Restrict it and the settings file to the account running the command.

```sh
airsweeper listen sync --dsn-file writer.dsn --database calls/listen.db
airsweeper listen embed --dsn-file writer.dsn --settings embedding.json
```

The first command reads a snapshot of a version 2 SQLite store. Repeat `--database` to add another store. Use the same local paths on each pass. Replacing a store at its path removes events which have disappeared from every source. Moving the source database creates a second import source. The MP3 paths refer to the recorder's disk. Audio stays there.

When event text or field names and values contain a NUL character (U+0000), the search loader replaces it with the Unicode replacement character (U+FFFD) in the PostgreSQL copy. This applies to `listen sync` and shared harvest loads. The SQLite results stay unchanged.

On an existing copy run the second command with `--prepare` once as the loader to upgrade the tables without sending text. Older token reservations are valued at $0.13 per million.

The second command estimates the number of distinct texts, tokens and cost without sending text. It needs only PostgreSQL and a settings file. Here is a local example with an illustrative price per million input tokens.

```json
{
  "address": "http://localhost:8080/v1",
  "model": "example",
  "dimensions": 1024,
  "headers": {},
  "encoding": "cl100k_base",
  "tokens_per_day": 100000,
  "price_per_million": "0.10"
}
```

Only use `--execute` if you intend to send the selected text to that server. The command appends `/embeddings` to the address. It sends no metadata with the text. It sends plain sentences from checked, clear messages, including numbers. With [transcripts enabled](viewer/search-coverage.md), short English sentences may qualify even when digital call privacy is unknown. Text can include names, addresses and health details. Use an approved endpoint. The command reserves tokens against a shared UTC daily cap and a $10 lifetime limit before each request. A failed request keeps its reservation. A text already reserved is never sent automatically again. Keep the budget, send records and vectors when rebuilding the search copy. Distinct texts share a vector within one model and dimension. The similarity index covers 1024 dimensions.

For a service, add `--loop 300` to either command to wait five minutes between passes. Include the `otel` extra for optional job telemetry. Preload the chosen tokenizer in the image with the same writable `TIKTOKEN_CACHE_DIR` at build and run time. Mount the login and settings files at run time. Neither command needs a radio. The embedding service needs no access to recordings or the SQLite folder.

### Short-range data

Use `airsweeper listen 868.300 --mode e9ca --save-data --database private/listen.db --out private`.
The mode selects a channel rate. A narrow voice cut cannot replace a wider packet recording.
Use `--mode` with one of the following names.

* Packet formats include `e9ca`, `fhss-23000`, `cc-76800`, `paired-fsk`, `paired-2400`, `si443x`, `v23-kermit`, `fsk-24100`, `fsk-9600-crc8`, `manchester-15625-crc10`, `manchester-16000-crc8` and `manchester-7812`. The private reader keeps checked `frame_hex` and `payload_hex` on `manchester-7812`. `cc-50000` and `cc-76800` keep the matched 16-bit `sync_word` and checked `frame_hex`. See the [detector reference](detectors.md) for the checks and test evidence for the four FSK and Manchester formats.
* Meter formats include `mbus-2400`, `mbus-n-b`, `wmbus`, `wize-ld1200` and `zigbee-subghz`.
* Home and sensor formats include `ramses2`, `zwave`, `x3d`, `toyota-tpms`, `telemetry-crc8`, `sensor-rtl433` and `eurochron`. The external rtl_433 program supplies X3D, Toyota, sensor-rtl433 and a fallback for Eurochron. The `eurochron` reader checks for Nexus-TH first because the same pulses can fit both layouts with different readings. Three matching rows support an observation, not a checked message. Earlier results change only if you read the original recordings again.
* Radio profiles include `lora`, `meshtastic`, `lorawan` and `meshcore`. Check the scope of the integrity result on each row. A valid header alone cannot verify a payload. With a passing PHY CRC-16, the reader decodes clear LoRa APRS reports (including top-level motion fields), LoRaWAN data headers (FOpts stay opaque without trusted 1.0.4 session context), public Meshtastic default-channel payloads (PSK 0 and 1-byte public aliases, public port numbers and telemetry measurements), MeshCore adverts, public `#Public` and common `#hashtag` group channels, and clear SuperLink `0xE0` SF5 headers. Published or default keys mark `key_source="default"` and retain `frame_hex`; unknown keys stay opaque and omit `frame_hex`. LoRaWAN MICs and Meshtastic application authentication are not verified by the PHY CRC.

For an already centred complex64 array, pass its actual sample rate as `channel_rate` to `decode_channel`. Device modes default to their rate in `listen_devices.DEVICES`. The original recording rate determines absolute sample offsets.

A mode's default rate is not a measured minimum. For example, `listen` selects 500 ksample/s for `ramses2`. A 100 kHz harvest channel from a 1 MS/s recording keeps 250 ksample/s in its saved clip. The same invented RAMSES frames passed their checks at 200, 250 and 500 ksample/s. This does not establish a lower limit on real signals.

For `tyre-rtl433`, keep the original recording if you might need a wider channel. The planner uses the observed width, which can cover only part of a burst. Resampling a clip cannot restore the missing frequencies. On a missed train of Renault tyre bursts, the reader can retry once at the channel's own 250 or 500 ksample/s. It requires matching readings from separate bursts. No checked result means no packet passed, not that the channel was silent. A missing or failed `rtl_433` is an error.

Use `cc-50000` for coherent 50 kbaud packets with a passing CRC; checked rows keep `sync_word` and `frame_hex`. In `fsk-30000`, a passing CRC-8/MAXIM-DOW check gives a checked message with `frame_hex` and protected `payload_hex`; a framing match without that check remains a measured observation. The `repeated-ppm`, `fsk-2504`, `polled-20000` and `pulse-12` modes keep corroborated repeated codewords as private partial messages. Their `decoded` field holds `frame_hex` and the fields that describe the repetition, and `partial_decode` records why the row is not a full check. The command excludes partial messages from checked messages.

In `ffsk-3b28` mode, look in messages for packets that pass every block check and CRC-16/XMODEM.
The `frame_hex` field includes the final CRC and omits block headers and padding.
Bursts without a passing packet remain in observations. The reader does not interpret the payload.

Use `qam-10000` for bursts of 10 kbaud QAM packet radio in a 12.5 kHz channel. Each row gives the start and measured duration. On data bursts, `length` counts bytes before the two check bytes, including any parity. A filler burst has `filler` set and no byte count. Checked QPSK frames keep their BCH-verified bytes in `frame_hex`; passing 16QAM and 64QAM frames keep their CRC-16/X-25-verified bytes in `frame_hex` and report `check` as `CRC-16/X-25`. Failed checks and filler bursts omit `frame_hex`.

A checked QPSK message gives `data_bytes` after removing parity. BCH can repair up to four bits per word even if the trailing check bytes are damaged. Five to nine repairs in any word also need CRC-16/X-25 to pass on the repaired frame. For the shortest coded frame of 15 bytes, random bits pass either route about once in 396 million attempts.

Where present, `crc_ok` reports the frame check. For uncoded 16QAM and 64QAM the reader tries the received symbols once, without changing bits. A random frame passes once in 65,536 tries on average, so a passing CRC is a checked message. The reader has recovered checked QPSK frames from recordings. Uncoded CRC passes have only been verified on invented signals.


#### Look up a clear meter telegram

For a one-off check, install [wmbusmeters 3.0.0](https://github.com/wmbusmeters/wmbusmeters/tree/3.0.0) separately on your `PATH`. The image does not include it. From the source checkout, pass one authorised, clear wireless M-Bus format A frame as binary, including its block checksums:

```sh
uv run --locked python tools/listen_meter_cli.py < clear-frame.bin
```

The tool checks the frame with the built-in meter reader before passing a clear reading to the local program. It uses a temporary profile, not your meter settings. It prints only the medium, for example `{"media":"water"}`, or `{"media":null}` if no driver replies. A bad frame, missing program or failed lookup gives an error and a non-zero exit. Neither `listen` nor harvest runs this tool automatically.

Tests used invented readings and a stand-in, not an installed decoder or a recording.

#### Test a local packet rule

To try a rule without installing it, copy the [length-prefixed 2-FSK example](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/data/packets/fsk-length-30k.toml) to `trial.toml`. Set the sync bytes and bounds for your signal. Omit `crc` if the packet has no check. Both commands run the same test:

```sh
airsweeper analyse packet trial.toml burst.sigmf-meta
airsweeper listen packet trial.toml burst.sigmf-meta
```

Supply one centred SigMF recording with no known gaps and at most four million samples. Keep the rule within 16 KiB. The command reads the whole file as one channel. It prints JSON with the number of framed bursts, distinct complete check trials, matches and certainty. It saves no packet, changes no installed rule and writes no catalogue or listen rows.

The two commands above also accept the version 2 rules below. Invalid rules are rejected before the recording is opened. A sample rate outside the rule's range is an error.

For a different 2-FSK layout, try this version 2 rule. It uses a plain alternating lead and a plain sync word, then reads the body most significant bit first. Supply at least ten samples per three symbols and at most 1024 samples per symbol.

```toml
version = 2
format = "2-fsk"
baud = 30000
deviation_hz = [12000, 27000]
max_offset_hz = 9000
burst_symbols = [100, 330]
preamble_symbols = [58, 70]
missed_transitions = 2
sync = "0ABC"
facts = ["symbol_rate", "octets"]
lengths = [15, 16]

[body]
length_octet = 0
extra_octets = 3
whitening = "pn9"
check = "CMS"
```

`lengths` lists permitted total sizes after sync, including the check. Add `extra_octets` to the non-zero byte at `length_octet` to get that size. For a fixed size, omit all three settings and put `octets = 15` in `body`. Omit `whitening` for plain bytes. Set `coding = "manchester"` in `body` to take the first chip of each opposite pair before removing whitening. The body must be complete and fewer than eight extra chips may follow it.

Omit `check` for an unchecked body. The CRC choices are `MAXIM-DOW`, `CMS`, `UMTS`, `ARC` and `IBM-3740-LE`. The last two send the low byte first. Use `check_start` to exclude leading bytes from the check. All offsets start at zero after sync. `sum8` tests the low byte of the sum but cannot establish a decode.

The optional `facts` above are the only public fields. Put `repeats = 3` before `[body]` to require three equal bodies. Add `private_bits = [0, 8]` there to compare just the first byte of equal-length bodies. The end bit is exclusive. These values stay in memory and never appear in the summary. Framed bursts can count even when their check fails. Trials and matches are counted before the repeat filter, so they need not equal the burst count. `facts` appears only when a burst is accepted.

The version 2 `2-fsk` rule uses these top-level settings. Unless a default is shown, the setting is required. Bounds are inclusive unless stated otherwise.

| Setting | Default | Meaning |
| --- | --- | --- |
| `version` | - | `2`. |
| `format` | - | `"2-fsk"`. |
| `baud` | - | Integer symbol rate from `100` to `1000000`. |
| `deviation_hz` | - | Two increasing integer bounds from `1` to `baud`; measured deviation must be strictly between them. |
| `max_offset_hz` | - | Integer from `0` to `baud`. |
| `burst_symbols` | - | Two increasing integer bounds from `1` to `4096`. Every allowed frame must fit strictly inside them. |
| `preamble_symbols` | - | Two increasing integer bounds from `16` to `1024` for the alternating lead. |
| `missed_transitions` | - | Integer from `0` to one quarter of the lower preamble bound, rounded down. |
| `sync` | - | Exact sync as 2 to 16 hexadecimal octets. |
| `lengths` | - | For a length-prefixed body, 1 to 255 permitted total sizes, each at most `255` octets. Omit for a fixed body. |
| `repeats` | `1` | Number of matching bodies required, from `1` to `32`. |
| `private_bits` | omitted | Half-open bit range within every allowed body. Requires `repeats` greater than `1`. |
| `facts` | `[]` | Up to two entries, chosen from `"symbol_rate"` and `"octets"`. |

The `[body]` settings describe the bytes after sync. Set exactly one of `octets` and `length_octet`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `octets` | - | Fixed total body size, at most `255`, including the check. |
| `length_octet` | - | Zero-based position of the non-zero length byte, from `0` to `254`. |
| `extra_octets` | `0` | Integer up to `255` added to the length byte. For a length-prefixed body it must exceed `length_octet`; omit for a fixed body. |
| `coding` | `"nrz"` | `"nrz"` or `"manchester"`. |
| `whitening` | `"none"` | `"none"` or `"pn9"`. |
| `check` | `"none"` | `"none"`, `"sum8"`, `"MAXIM-DOW"`, `"CMS"`, `"UMTS"`, `"ARC"` or `"IBM-3740-LE"`. |
| `check_start` | `0` | Zero-based first protected octet, up to `255`. A non-zero value requires a check. |

A body must include its length byte, if used. If it has a check, it must include at least one octet from `check_start` before the terminal check. Each allowed length must also exceed `extra_octets`.

For pulse gaps, add `version = 2` and `format = "ppm"` to the [pulse example](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/data/packets/ppm-24.toml). Durations are in microseconds. The count is of matching trains, not rows. For a repeated header, take the [coherent example](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/data/packets/repeated-fsk-header.toml), replace `widths_hz` with `version = 2` and add `format = "coherent-header"`. The count excludes the first occurrence. Both formats measure repetition only.

All settings in these two version 2 formats are required. For `ppm`, use integers and a sample rate no greater than `4000000` samples/s, with at least four samples in the shorter of `high` and `short`.

| Setting | Meaning |
| --- | --- |
| `version` | `2`. |
| `format` | `"ppm"`. |
| `bits` | Bits per row, from `8` to `128`. |
| `repeats` | Matching rows per train, from `2` to `32`. |
| `high` | Pulse duration from `100` to `5000` microseconds. |
| `short` | Short gap duration, at least `100` microseconds. |
| `long` | Long gap duration. |
| `separator` | Gap between rows. |
| `tolerance` | Gap tolerance, at least `1` and less than `short`. |

The timings must satisfy `short + 2 * tolerance < long` and `long + tolerance < 0.77 * separator <= 7700`. Each matching row must contain both short and long gaps.

For `coherent-header`, the recording rate must be at least twice the largest configured rate and at most `4000000` samples/s.

| Setting | Meaning |
| --- | --- |
| `version` | `2`. |
| `format` | `"coherent-header"`. |
| `rates` | One or two symbol rates from `20000` to `200000` baud. |
| `tolerance` | Fractional clock tolerance greater than `0` and at most `0.05`. |
| `preamble` | Even number of alternating symbols from `16` to `128`. |
| `octets` | Header size from `4` to `32` octets. |
| `repeat_errors` | Maximum differing bits in matching headers, from `0` to `octets`. |

Each header is compared with up to 16 preceding headers. A repeated header counts once for each occurrence that matches a predecessor.

No framing match gives `UNKNOWN`. Framing alone gives `MEASURED`. Only a verified CRC without a repeat filter can reach `DECODED`, using the distinct-trial test below. Even a 16-bit CRC receives credit for only eight bits. That result applies to the format in this file only, not to individual packets or a wider recording. Choose the rule before testing on a fresh recording. Trying different rules on the same data invalidates the single-test probability bound. The CLI checks used synthetic recordings only.

#### How much does a 30 kbaud match tell you?

Both the sweep and `fsk-30000` keep a size measurement when the framing fits,
even if the empirical CRC-8/MAXIM-DOW check fails or the tail is up to six bits
short. The first two bytes after sync are **unprotected**. The first supplies the
length for framing only. Neither reader identifies the transmitter.

When the CRC-8/MAXIM-DOW check passes, private `fsk-30000` keeps a checked
message with `frame_hex` covering the length, unprotected octet, protected
payload and CRC, and `payload_hex` covering the protected payload octets. A
framing match without that check remains a `measured` observation. The sweep
can report `decoded` for the format alone, only on channels with at least one
matching check. The sweep must finish every channel tried for this format and
have full coverage with no known sample loss. A cut cannot establish this.

The sweep counts all `n` distinct complete packets with the required framing
and length, including failed checks. A short tail is not a trial. The sweep
counts `k` matches among them. Copies with identical protected bytes and
terminal byte count once across all windows and channels in the recording,
even if the unprotected header differs. Different terminal bytes for the same
body count as separate trials. Assuming independent uniform terminal bytes,
the chance of at least `k` matches in `n` trials is the binomial upper tail
with probability `1/256` per trial. The sweep tests this once at the end and
requires a result strictly below `0.000001`. Three matches in five qualify.
Three in six do not. This model need not hold for other structured signals.

For a noise estimate, suppose the bits **after** burst selection, clock fitting
and slicing are independent and equally likely within each candidate. Each
active run gets one start, one clock and one polarity. Count all nine possible
sync starts after 60 to 68 symbols, including non-byte alignments. At most
three of the first 59 transitions can be missing. Either initial bit works.
Then 16 sync bits must match, one of two length bytes must follow and the
terminal byte must agree. Adding the chances gives an upper bound per run of
`9 × (1 + 59 + 1711 + 32509) / 2^59 × 2 / 2^32`. This does not assume that
overlapping searches are independent.

For a whole recording, add the run limits for every window of every channel
and piece in both readers, counting overlaps again. Runs in a window are
disjoint and longer than 270 symbols. For `N` samples at `fs` samples per
second, count at most `floor(N × 30000 / (270 × fs))` runs. For example,
on one continuous four-second channel at 240000 samples per second:

* The sweep searches three 1.32 second windows and one second: at most `3 × 146 + 111` runs.
* Listening searches three 1.015 second windows and one second: at most `3 × 112 + 111` runs.

That gives at most 996 runs or 8964 sync starts, so the model puts the chance
of any check agreement below `2.49 × 10^-19` per such recording. For framing
alone multiply by 256, giving less than `6.36 × 10^-17`. Filtering and the fitted
clock and threshold can correlate bits. This is not a guarantee for radio noise
or interference.

Neither reader reported a match in 16 synthetic noise recordings of that size
(64 seconds in total). The two readers saw the same recordings. With zero hits
in 16 independent trials, the one-sided 95% upper confidence limit for a hit in
either reader is `1 - 0.05^(1/16)`, about 17%. The test does not establish a
one-in-a-million rate.

### Times from external readers

rtl_433 gives a relative packet time. The reader subtracts its leading pad and
adds the channel offset. M17 data uses the sample of the checked setup frame.
For dsd-fme a unique checked DMR link header takes precedence (`time_basis=link`).
Otherwise the reader uses the first voice burst (`time_basis=frame`) when the
slot, file order, audio length and any known caller details give just one start.
On late entry the decoder may report colour zero. Zero is a valid colour, so
only checked links agreeing on the slot, both addresses and one other colour
can correct it. A slot alone is not enough.

A WAV can cover several runs separated by pauses. It stays one file timed from
the first run. Its duration counts audio, not the gaps. For a unique placement
the database also keeps `voice_runs`, pairs of start and stop times in seconds
from the start of the recording. One run ends no later than its audio length
from the first voice burst. For several runs the audio length alone cannot say
which ended early. The reader keeps each upper bound unless a checked
terminator identifies the shorter run. It checks timed indications against
each run separately. An indication on any run applies to the whole file.
The harvest compares copies by overlap between runs, not across the pauses.
It also uses that clock to keep only the audio and run times owned by each
processing window. If the run lengths are upper bounds, it apportions the
audio by their lengths, using the same sample boundary on both sides.
One or two missing syncs on the same voice clock can belong to the call if
its length fits and no checked terminator separates the runs. A file that
fits nowhere does not set a time limit on its neighbours.

Rows without run times keep the original start and duration estimate.

Where the start is uncertain, and for other dsd-fme modes, the first call
follows RF onset or the first sync after a long carrier. Later WAVs in a slot
use elapsed audio. Their `time_basis=elapsed` is an estimate within the
transmission from `onset_utc` for `time_window_s`, since audio can omit pauses.
An untimed encryption indication that cannot be matched to one call gets a
separate metadata row with `time_basis=range`.
Its time marks the transmission window start, not a call onset, and
`time_window_s` gives the window length. Audio whose encryption state is
unknown is kept. A harvest first compares every tuning of the recording: if one
reading of a call signals encryption, no reading of that call keeps its audio.
Readings are of one call when they share type, both parties, slot, carrier and
at least half of the shorter reading's time. Audio stays when that is not
certain, such as with an unknown party. Checked DSD positions use matching native frames or a
transmission range. Tests of this attribution use synthetic input and decoder
stand-ins. The Codec2 loopback test does not establish FreeDV speech reception.

## Voice synthesis on Linux

Use a trusted DSD-FME Unix Makefiles build linked to shared mbelib, a local
mbelib-neo installation with headers and a static archive, GNU binutils and
the C and C++ compilers. Check the third-party terms before building. From
this checkout, choose a new output directory.

```sh
just decoder-neo ../dsd-fme/build ../mbelib-neo/install ../voice-tools
export PATH="$PWD/../voice-tools:$PATH"
```

This builds a standalone reader and a pool. To use the new pool, pass it explicitly to
`--decoder-pool`. See [digital voice selection](decoders.md#digital-voice-selection) for
which reader and codec each mode uses.

Builds tested with FME d2b36f9 and mbelib-neo 9366601. Keep both source
revisions fixed when comparing results. The build copies and renames Neo's
symbols to isolate its incompatible data structures. A fixed random seed
makes replay repeatable within the same build and input order.

### Replay from an MP3

The new reader stores corrected speech bits with the audio in a private
ID3v2.4 frame. It holds no IQ, channel parity or soft decisions. Keep the
original MP3 because retagging or transcoding can strip private frames.
The existing audio and database formats still work without the tag.
The old standalone FME binary does not supply these records. Fusion uses
the Neo payload log only when all frames match the WAV lengths. The
call row keeps unknown privacy as unknown. Its MP3 carries the frames too.
If encryption is signalled, the call loses its audio and frames together.

Use `airsweeper.listen.frames.read(path)` to iterate in playback order.
Each record gives the speech rate (2450, 2400 or 4400), first retained
sample relative to call start at 8 kHz, samples to skip and keep within
the decoded 160 samples, C0 and total correction counts, and bits packed
most significant first. AMBE uses the first 49 bits and IMBE uses all 88.
A join can split a frame between segments. Decode each whole frame, then
take `pcm[frame.skip:frame.skip + frame.length]`. Playback times do not
identify gaps where the receiver never produced a frame. Decoder history
before the cut is unavailable, so a new rendering can differ at the start.

On disk the owner is `airsweeper/mbe/1`. Each run starts with a big-endian
one-byte codec (1 for 2450, 2 for 2400, 3 for 4400), two-byte initial skip
and four-byte retained sample count. Each 20 ms record has two error bytes
and seven or eleven parameter bytes. The extra space per hour is 1.62 MB
for AMBE or 2.34 MB for IMBE, plus seven bytes per run and one tag header.
Private staging WAVs carry the same runs in an `asvf` RIFF chunk until
the harvest has joined and checked the whole call.

---
description: What airsweeper does and where to start.
kind: explanation
reader: operator
---

# airsweeper

airsweeper scans radio spectrum and shows the signals it finds on a web page.

The recorder saves samples as it tunes across the band. A separate analyser looks for signals above the noise and asks its detectors to identify them. You can inspect the results, including unknown signals, on the page.

## Where to go

- New here: [getting started](getting-started.md).
- [From recording to search](workflow.md): how record, scan, plan, harvest and load fit together.
- [Which radios work](radios.md), and [every setting](configuration.md).
- [The built-in web page](web-page.md) reads a local SQLite catalogue.
- [Set up the viewer](viewer/setup.md) to search PostgreSQL, or [bring an existing sweep across](viewer/replacing-old-pages.md).
- [Running it day to day](operations.md): disk space, analysing again, taking samples out.
- [Try a shared harvest](shared-harvest.md) with generated recordings and two workers.
- [Export and search calls](listen.md) from recordings you are authorised to use.
- [Watch a command](telemetry.md) with optional traces, metrics and logs.
- [What it can recognise](detectors.md), [how well](benchmark.md) and [what decodes what](decoders.md).
- [Law and privacy](law-and-privacy.md). Read this before you listen to anything.

## How sure is a name?

| Word | What it means |
| --- | --- |
| Decoded | Data was read, and its checksum or error-correcting code was right. Noise passes less than once in a million recordings. |
| Measured | The waveform has the timing or structure that defines the type, such as a known sync pattern at the right interval. |
| Likely | The width, the place and the shape fit, but that is not proof. |
| Unknown | Nothing recognised it. |

A type whose name was given wrongly too often in the [benchmark](benchmark.md), or was never measured, is called experimental and never shown as more than "likely".

An unknown signal under 10 dB is listed apart, as "too weak to name", since hardly any detector works at that strength. Unknown signals that look alike are put in one group.

## Reading the evidence

A 25 ms hop is too short for a POCSAG or FLEX preamble. A series of such hops still leaves the pager
name blank, unless the decoder finds a run of words that pass their error checks. An isolated DMR sync
can establish the radio mode at the measured level. It says nothing about what the slot carried.
A DMR terminator can end either voice or data. The detector checks its link control before
using it to distinguish the two. Data blocks alone still count as data.
Short link control can be checked when the survey splits a transmission at its guard dips.
This was tested with synthetic recordings at 5 and 10 MS/s.

Separate NXDN96 packets can start on different frame clocks. Each packet needs at least four
regular sync words with checked link information. Four NXDN96 frames last as long as one dPMR
sync interval, so the detector also checks for a valid dPMR channel code halfway between syncs.
Tests used real and synthetic NXDN96 and DMR signals and synthetic dPMR signals.

For heating controls, tyre sensors and packet radios, the evidence shows the frame count and the format
that passed its checks. RAMSES II reports the usual zero byte sum separately from the less certain
sum of one found on some frames with the high bit set. For the unnamed 433.916 MHz sensor, the evidence
can say whether the sequence continued across bursts. It leaves out the counter and the readings.

An E9CA packet identifies the framing used by HomeMatic-style radios. The 23,000 baud hopping format
uses 58 channels spaced 50 kHz apart. One checked packet identifies the format on that channel.
It takes several hops to establish the timing. Neither format identifies a product.

For V.23 data on FM, the decoder checks the serial framing and CRC-16/KERMIT, then discards the
characters. For EN 13757 format A at 2400 baud, the first block must pass its checksum. Compare
`good_blocks` with `blocks` to see whether the rest of the first reported frame also passed.
These four formats have been tested with synthetic recordings only.

For checked `fsk-24100` and `fsk-9600-crc8` bursts, overlapping candidates within the decoded
signal's range are marked as inside it. This rule leaves a candidate with its own measured or decoded
signal evidence separate, as well as one active at a different time. This was tested with synthetic
recordings.

Repeated 24-bit and 36-bit pulse-position formats can be recognised at a 25 kS/s channel rate.
This was tested with noisy synthetic recordings.

For Wize LD1200, the receiver checks the parity blocks and CRC before it reports the frame length.
For four-level telemetry it checks the HDLC frame. Neither result includes readings or identities.
A long PN9 test sequence has no checksum, so its evidence shows how many bits differed from the
expected pattern. These three detectors have been tested with synthetic recordings only.

For QAM packet radio at 10 kbaud, the receiver checks the error-correcting code of QPSK frames and
CRC-16/X-25 on uncoded 16QAM and 64QAM frames. This detector has been tested with real and synthetic
recordings.

To look for interference from an idle 100BASE-TX Ethernet link, use a sample rate of at least 4 MS/s
with at least 3 MHz of usable spectrum. The relative strengths of the lines must fit the idle pattern.
Other rows of regularly spaced lines remain ordinary combs.

Local electronic interference can be recognised beside other carriers or combs. This check needs
at least 4 seconds of samples. Above 2.5 MS/s and up to 10 MS/s, the sample rate must be a multiple
of 100 kHz. The detector checks the strongest group first. If it finds no interference there, it
can check one weaker group with a steady strongest line. At other rates above 2.5 MS/s the check
does not run. Recognition has been tested with synthetic recordings.

Display timing needs both a frame rate and a matching line rate in the envelope. A 60 Hz peak alone
cannot identify a display. Mains-rate pulses must repeat sharply, and drifting harmonics must sweep
together. These patterns describe interference without identifying the appliance. A radio signal
with its own measured or decoded evidence keeps a separate row. All three patterns have been tested
with synthetic recordings only.

[Follow jobs in Grafana](job-dashboard.md) with the optional OpenTelemetry exporter.

---
description: Where sweep detectors, synthetic signals and measured quality belong when you teach airsweeper a new signal.
kind: guide
reader: contributor
---

# Add a detector

A standalone sweep detector family usually has the files below. A family can share a module with related signals. Reading individual packets needs a [separate reader](#add-a-packet-reader-too).

| File | Holds |
| --- | --- |
| `src/airsweeper/data/types/<family>.toml` | what each type is called and is |
| `src/airsweeper/detectors/<family>.py` | the detectors, listed in `DETECTORS` |
| `src/airsweeper/synth/<family>.py` | generators for test signals, listed in `GENERATORS` |
| `tests/detectors/test_<family>.py` | the tests |
| `src/airsweeper/data/quality/<family>.toml` | the measured quality, written by the benchmark |

`paging` is a good family to read first.

## The detector

```python
class Example:
    name = "example"
    version = 1                      # raise it when the results can change
    scope = "channel"                # or "slice", to see the whole recording
    types = ("example",)
    needs: tuple[str, ...] = ()      # outside programs
    facts = {"frames": Fact("", 1, 1e6)}

    def wants(self, candidate: Candidate) -> bool:
        return 8_000 < candidate.width_hz < 30_000

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        frames = count_frames(subject.resampled(48_000))
        if frames:
            score = score_count(frames, 1)
            yield Evidence("example", Certainty.DECODED, score, {"frames": frames})
```

`wants` is a quick look at width and timing, never at a name. `subject.iq` is the signal at 0 Hz, filtered, at a rate that suits its width. `examine` yields nothing when it recognises nothing.

## The rules

- **Decoded** needs a checksum or an error-correcting code that noise passes less than once in a million recordings. A sync word alone is **measured** at best. What only fits is **likely**.
- **Never look at the band plan.** A detector must find a signal where nobody expects it.
- **Facts are measurements.** Declare each fact in `facts` unless it is a field from `SHARED_FACTS` in `model.py`. A call sign, address, number or position is never a fact. Message text goes in `content`, which is dropped unless the user asked for it.
- **A type that only says when a signal is on air** gets `timing = true` in its types file. Any other type is then a better name.
- **Say what a name rests on.** Each type has `told_by` in its types file, one of the words in `NAMED_BY` in `model.py`, such as `marker` or `rate`. The page shows it. Decoded results show `checksum` unless the basis is `decoder`.
- **A type told from its parent only by its settings**, such as a network on LoRa, gets `settings = true` and is **likely**. Report the parent as well. The page then shows the network, as likely.
- **Never log.**
- **A program that fails is an error**, never "nothing heard". `context.run_tool` sees to that.
- **Take constants from the standard**, and name it at the top of the module. If all you have is another decoder, say so.

## The generator

It returns samples for a number of seconds, with a mean power of 1 while on air. Write it from the standard, not from your detector: a mistake made twice does not show. Put any text or number in the message in `markers`, so that a test can prove that it does not reach the database.

## Measure it

```sh
just quality example
just bench --family example --trials 4
```

Write the quality file first. This runs in the image so the same outside programs are available as in CI.
Then check the family with the short profile. CI checks all families in six shards. It uses four trials per level or at least eight for a low positive floor. Types needing over ten seconds run only in the full profile.

`bench --update-quality` refuses to write anything when a program is missing. A type that is given wrongly in more than 1% of trials is marked experimental, and its name is then shown as "likely" at most. One that is right in fewer than 90% of trials at 15 dB is listed as "misses some".

### Optional modulation advice

`airsweeper.modulation_advisor.ModulationAdvisor` compares isolated OOK and FSK examples in Python. It is not registered. Only an explicit call to `examiner.ask(advisor, channel)` runs it. No sweep, harvest or catalogue uses the result.

Supply separate reference and calibration cuts for `ook-device` and `fsk-device`, each with 8,192 complex samples at 48 kS/s. Choose `minimum_z` on separate negative scenes. The advisor compares spectral shape and envelope, then checks the winning margin against the distribution for that class. It gives no hint if the margin is too small or both examples are too far away. A hint is at most `likely`. It is not a decoded name or a probability. Recalibrate when the examples change.

### Receiver impairments

To compare a family in clean and impaired synthetic scenes, run:

```sh
just bench --profile impairments --family example --trials 4
```

Each pair uses the same signal, noise, sample rate and seed at 15 dB. The stressed scene adds tuning error, drift, fading, a stronger adjacent carrier, mild clipping and eight-bit sampling. The delta is the change in the share named correctly, in percentage points. Each row combines several effects, so a drop does not isolate one cause. The report also counts false names in 15-second scenes of noise and interference.

This profile uses one process and one pair per type and rate by default. It reports combinations that cannot fit the rate or the 36 million sample limit. It neither applies the CI floors nor writes quality files.

To try it among your own real signals, without printing anything about them:

```sh
uv run airsweeper bench --family example --profile local --background FOLDER
```

## Measure framing without reading traffic

TETRAPOL and ProVoice are examples of measuring clear framing only. TETRAPOL requires six consecutive
sync markers at 20 ms intervals. ProVoice requires two full-length traffic-channel sync markers and
ignores the shorter conventional marker. Neither checks a traffic frame, identifies a user or reads
voice. A framing match does not establish whether traffic is encrypted.

Both have been tested only with synthetic input: intact markers, damaged markers, the wrong cadence
or too few markers, and noise. Do not treat a synthetic match as confirmation on the air.

The 1030 MHz legacy interrogation detector measures repeated Mode A or C pulse triplets, including
P2. It needs a recording at 5 MS/s or more with 4 MHz of usable spectrum centred on 1030 MHz. It
reports timing and counts in a matching window, not replies or aircraft identities. Its tests use
synthetic IQ only.

Aero has a sweep detector (`aero`) that names the four rates: `inmarsat-aero-600`,
`inmarsat-aero-1200`, `inmarsat-aero-10500` and `inmarsat-aero-8400`. The matching explicit
readers are `inmarsat-aero-600`, `inmarsat-aero-1200`, `inmarsat-aero-10500` and
`inmarsat-aero-8400` in listen, or `packet-inmarsat-aero-600`, `packet-inmarsat-aero-1200`,
`packet-inmarsat-aero-10500` and `packet-inmarsat-aero-8400` in harvest. They need the file-only
SatDump Aero adapter, `satframe`, on `PATH` on Linux with libseccomp. Stock `satdump` is not a
substitute. The reader blocks socket creation, keeps every CRC-16-valid signal unit with
`frame_hex`, direction, channel type and aircraft address where sent, joins ACARS, ADS-C and CPDLC
messages and marks incomplete messages. The 8,400 bit/s C-channel keeps signalling and call details
but no AMBE audio because the codec licence does not allow redistribution here. The automatic tests
use invented IQ and a stand-in for the adapter; the optional
`test_real_adapter_on_invented_aero` exercises the installed adapter on the same invented IQ.

## Add a packet reader too

A sweep detector names signals. Reading individual packets also needs a single-channel reader.

1. Implement the family in `src/airsweeper/listen_<family>.py`. Test its version, checked frames, noise and incomplete frames with invented samples.
2. Add a `PacketProtocol` to `src/airsweeper/packet_protocols.py`. Give device readers their input rate and mark narrow modes only when the file bank can carry them. Mark measurements that can lack a check. Choose public filter names, not received values.
3. Run `airsweeper listen modes` and try the mode on an invented channel. Check the `packet-<mode>` harvest reader on the same signal. The listen and harvest commands supply the registered names to telemetry. Never add decoded data to a label.
4. Check the viewer's packet list and field filters. Run `uv run pytest tests/test_packet_protocols.py` for registration parity. A new protocol still needs its own signal tests.

## Before you open a pull request

Say what you tested with: real recordings, synthetic ones, or nothing. Never attach a recording made off air.

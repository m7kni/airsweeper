# airsweeper

> [!WARNING]
> **airsweeper is new and changes every day. Please don't rely on it end to end yet.** Commands, settings, stored data and pages can change without notice, and the documentation probably doesn't match the code in places. This warning will go when that is no longer true.
>
> You're welcome to try it by pointing your own coding agent at this repository. Have it start with [AGENTS.md](AGENTS.md), and trust the code where it and the documentation differ.

airsweeper sweeps radio spectrum with one or more software-defined radios (SDRs) or analyses existing SigMF recordings. Its built-in web interface shows the signals it found, how it identified them and which ones are still unknown.

[Try the demo without a radio](#try-it-without-a-radio) · [Import recordings](docs/operations.md#import-recordings) · [Set up an SDR](docs/getting-started.md#set-up-for-a-radio)

![The spectrum page of the built-in demo, with named signals listed under a chart](docs/images/spectrum.png)

- **It names what it hears.** The [detector list](docs/detectors.md) covers signals such as airband voice, DMR, ships' AIS and LoRa, with evidence for each detector and gaps in coverage. [What decodes what](docs/decoders.md) shows which programs read recordings.
- **It says how sure it is.** *Decoded* means that a checksum was right. *Measured* means that the waveform has the structure that defines the type. *Likely* means that it only fits. The rest is *unknown*, and stays easy to look into.
- **It keeps samples in SigMF.** When a detector gets better, [analyse the saved recordings again](docs/operations.md#analyse-again).
- **It works without a radio.** The demo invents a small world of signals and analyses it for real.

The pictures show invented signals and calls, as does everything else in this repository.

## What you get

Every signal has its own page, with what its name rests on and a waterfall.

![The page of a DMR signal, with its facts above a waterfall](docs/images/signal.png)

[Search and play exported calls](docs/listen.md#search-and-play-conversations) locally, or open **Calls** in the private viewer for transcripts and messages.

A personal collection keeps examples of each kind of signal over time.

![The signal collection, with a small spectrogram for each entry](docs/images/collection.png)

The [built-in web page](docs/web-page.md) reads the local sweep catalogue. The separate [viewer](docs/viewer/setup.md) reads a PostgreSQL search copy. See [how to open a saved sweep in the viewer](docs/viewer/replacing-old-pages.md).

For authorised recordings, [export digital voice calls and checked positions](docs/listen.md) with the separate `airsweeper listen` command.

## Try it, without a radio

With Git and [uv](https://docs.astral.sh/uv/), try the analysis in a POSIX shell. This needs neither Docker nor a database server.

```sh
git clone https://github.com/m7kni/airsweeper.git
cd airsweeper
uv run --locked --no-dev airsweeper demo --no-web --data "$(mktemp -d)"
```

Look for `analysed N of N` and a list of signals. To explore them in a browser, [run the viewer demo](docs/getting-started.md#try-the-demo) with Docker. It uses temporary PostgreSQL storage. Press Ctrl+C to stop and remove the database.

## Use your radio

Use [Docker](https://docs.docker.com/get-started/get-docker/) on Linux and [check the image version](docs/getting-started.md#choose-the-image) before connecting a radio. On a fresh data volume, save `country = "uk"` so `plan` and `up` use the same country pack. The `printf` command replaces any existing `/data/config.toml` in the volume. To keep other settings, edit your config file and follow [Choose the settings](docs/getting-started.md#choose-the-settings) instead.

```sh
mkdir radio-setup && cd radio-setup
curl -fO https://raw.githubusercontent.com/m7kni/airsweeper/main/compose.yml
docker compose run --rm airsweeper doctor
printf '%s\n' 'country = "uk"' | docker compose run --rm --no-deps -T --entrypoint sh airsweeper -c 'cat > /data/config.toml'
docker compose run --rm airsweeper plan
```

`doctor` says which radios it can see. `plan` estimates the time and disk space without recording. Choosing a country pack does not narrow the default sweep. Check the estimates before starting:

```sh
docker compose up -d
```

[Getting started](docs/getting-started.md) explains each step and what to do if no radio is found.

| Radio | State |
| --- | --- |
| Airspy Mini | Recorded on hardware at 3 and 6 MS/s |
| RTL-SDR | Recorded on two sticks at 2.4 MS/s |
| Airspy R2 | [Recording and recovery checked on hardware](docs/radios.md#airspy-r2-recording-checks) |
| HackRF One and SDRplay RSPduo | Experimental, [checked on hardware in receive-only use](docs/radios.md#hackrf-one-and-rspduo-hardware-checks) |
| bladeRF, other SDRplay and SoapySDR receivers, HF+, HydraSDR and ka9q | Experimental, not proved on hardware |
| Recordings from other radios | [Import supported SigMF recordings](docs/operations.md#import-recordings) |

See [radio test results](docs/radios.md) for the scope and limits of those checks.

## What it needs

About 4 GB of memory while it analyses. A first pass from 24 MHz to 1.7 GHz with an Airspy takes about 50 minutes and 30 to 60 GB. airsweeper always leaves some of the disk free, 20 GB unless you change it.

## Before you switch it on

In the United Kingdom it is an offence to tell others what was in a message that was not meant for you, or who sent it. Other countries have their own rules. That is why airsweeper stores types, counts and measurements, and **not** what messages say, unless you turn that on. Read [Law and privacy](docs/law-and-privacy.md).

## How good is it?

The detector benchmark uses generated signals at several strengths, in noise and among interference. See the [benchmark](docs/benchmark.md) and [what each detector was tested against](docs/detectors.md). A few have also been run on real recordings, and the table says which.

## More

- [Getting started](docs/getting-started.md)
- [Radios](docs/radios.md) and [settings](docs/configuration.md)
- [Running it day to day](docs/operations.md) and [sharing a harvest across machines](docs/shared-harvest.md)
- [Search and play saved results in the viewer](docs/viewer/everyday-tasks.md)
- [Add a detector](docs/adding-a-detector.md) and [add a country](docs/country-packs.md)
- [Optional traces, metrics and logs](docs/telemetry.md)
- [How it is built](docs/designs/architecture.md)

## Licence

MIT. The container image also holds other programs with their own licences, listed in [THIRD_PARTY.md](THIRD_PARTY.md). The UK pack contains information from Ofcom's Wireless Telegraphy Register under the Open Government Licence v3.0.

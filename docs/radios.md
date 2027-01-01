---
description: Which radios work, how they were tested, and how to use several.
kind: reference
reader: operator
---

# Radios

Use this table to choose a driver. Recording with a radio and reading a saved file from that model test different parts of airsweeper.

| Radio | `driver` | Slice | Tested |
| --- | --- | --- | --- |
| Airspy R2 | `airspy` | 10 MS/s, 8 MHz used | [recording and recovery checked on hardware](#airspy-r2-recording-checks) |
| Airspy Mini | `airspy` | 6 MS/s, 4.8 MHz used | recorded on hardware |
| Airspy HF+ Discovery | `airspyhf` | 80% of the selected rate | experimental, C library stand-in only |
| HydraSDR RFOne | `hydrasdr` | 80% of the selected rate | experimental, C library stand-in only |
| Existing radiod IQ channel | `ka9q` | fixed by the sender | experimental, generated samples through a callback stand-in only |
| RTL-SDR | `rtlsdr` | 2.4 MS/s, 2 MHz used | recorded on two sticks |
| bladeRF | `soapy` | 2 MS/s, 1.6 MHz used when available | experimental, generated samples through a stand-in, untested on a real radio |
| Other installed SoapySDR modules and SoapyRemote | `soapy` | module dependent | experimental, local and remote stand-ins only |
| HackRF | `soapy` | module dependent, signed 8-bit IQ | experimental, receive only, [HackRF One checked on hardware](#hackrf-one-and-rspduo-hardware-checks) |
| SDRplay through SoapySDR or SoapyRemote | `sdrplay` | module dependent, signed 16-bit IQ | experimental, [local RSPduo checked on hardware](#hackrf-one-and-rspduo-hardware-checks) |
| None | `synthetic` | 2.4 MS/s | generated samples in CI |

Use `rate_hz` to override the preferred rate. It need not be a listed rate. The clock check can detect a rate error over 10% after four whole seconds of measurements excluding the final second. Shorter recordings may reveal only larger errors.

On 28 December 2026, airsweeper completed all 15 six-second recordings across two RTL-SDR sticks at 2.4 MS/s. The clock check found no loss. `rtl_sdr` does not report dropped samples, so this cannot rule out short gaps. A 30-second recording also worked. A second run refused a busy stick and reported a missing stick.

On the same day, an Airspy Mini recorded 30 seconds at 6 MS/s with no dropped samples reported.

On 29 December, `doctor` found the Airspy Mini and its tuning range. A pass over 30 MHz made seven 20-second recordings at 6 MS/s. Two 60-second recordings followed. All nine were complete. The driver reported no drops or gaps.

An Airspy Mini at 6 MS/s and an RTL-SDR at 2.4 MS/s also recorded together for about a minute on one computer while it was analysing recordings. Both recordings were complete. Neither check reported a loss, but the RTL-SDR check used the clock alone.

Recovery after unplugging was not tested with the RTL-SDR or either Airspy Mini.

Radios sharing a pass divide the work. If the wider radio covers the whole range, the other can finish normally without recording anything.

Airspy R2 and Mini use a continuous callback for live and agent sessions. A reported loss fails
the session rather than joining samples across the gap. The RTL-SDR program runs without a sample
limit. It cannot change tuning or gain in place, so open another session for those changes. Neither
driver restarts for a recording trigger. The [Airspy R2 viewer checks](#airspy-r2-viewer-checks) used
hardware. Airspy Mini and RTL-SDR live and agent tests used stand-ins.

Airspy R2, Mini and RTL-SDR in tuner mode cover 24 MHz to 1,766 MHz. For unsupported radios, [import](operations.md#import-recordings) what other programs record as SigMF.

## Airspy R2 recording checks

In a signed image, an Airspy R2 at 10 MS/s completed 60 alternating one-minute watches to local disk in
61.4 minutes. No samples were reported lost or clipped, no loss counts were unknown, and all file hashes
passed. Pauses of 0.16 to 2.75 seconds between watches mean this was not an uninterrupted stream. Recovery
after a forced stop was checked separately.

In an Airspy R2 sweep with the published `:main` image, the radio was unplugged and plugged back in mid-pass. The recorder reported a USB error, retried after 2 s and 4 s, and resumed without intervention. It completed all 36 ten-second slices with no lost samples reported. The container needed a [USB bus bind mount and device rule](getting-started.md#keep-usb-access-after-reconnecting) to see the reconnected radio.

### Airspy R2 viewer checks

Receive-only checks used an isolated amd64 candidate image with networking off and `bias_t = false` in
the settings. Aerial power off was a setting, not a measurement.

- **Operations:** The configured agent ran at 2.5 MS/s. In two pin and resume cycles, the page confirmed
  that the receiver held one tuning when pinned and returned to three when resumed. A clean interrupt
  released the receiver. Neither unplugging the receiver nor losing the database during an assignment
  was tested.
- **Live:** At the same sample rate, Chromium carried wideband FM stereo audio and waterfall updates
  during a 30-second recording and accepted a retune. Audio kept streaming on Search while the
  waterfall stopped, then the waterfall returned on Live. The recording showed no clipping.
  Dropped samples were not counted. Listening by ear, a second receiver, CW and takeover by a planned
  recording were not checked.

## Native receivers

List `airspyhf` and `hydrasdr` explicitly. Neither library ships in the image. Only one radio of each of these families can be in use at once. No hardware test has been made.

* Airspy HF+ Discovery needs `libairspyhf.so.0`. The planner covers 9 kHz to 31 MHz and 60 to 260 MHz separately. The driver saves floating-point IQ. Manual gain is negative attenuation, from -48 to 0 in steps of 6 dB.
* HydraSDR RFOne needs `libhydrasdr.so.0`. It covers 24 MHz to 1,800 MHz. Gain is a linearity index from 0 to 21. It saves signed 16-bit IQ. The driver disables sample packing on open, as for Airspy R2 and Mini.
* RTL-SDR needs Osmocom `librtlsdr` with bias tee control. A separate process opens the stick and checks its serial. Only unpowered use accepts an unambiguous prefix or suffix. Direct sampling bypasses the tuner and uses its own range up to 28.8 MHz. If the program does not confirm the requested input or non-zero correction, the recording fails.

## Existing radiod channels

For a radio such as the RX-888 MkII feeding radiod, install `ka9q-python` separately. Select `driver = "ka9q"` and supply all four `ka9q_` settings and `rate_hz` from [Settings](configuration.md). Use a trusted network and an existing little-endian floating-point IQ channel. Check the format, centre and rate at the sender. The receiver does not discover or reconfigure the sender. It joins the specified multicast group only when you start reception. Gain and tuning belong to the sender. A reported gap or four seconds without a usable block fails reception rather than saving inserted silence.

## bladeRF

The image includes the SoapySDR 0.8 bladeRF module. It receives on channel zero by default. Run `airsweeper doctor` to see the tuning range and rate. If the radio is missing, check USB permissions for the container user and that the radio's programmable logic (FPGA) is ready. The image does not supply or flash firmware or FPGA images. Outside the container on Debian trixie, install `soapysdr0.8-module-bladerf`.

With no radio list, `airsweeper doctor` reports discovery failures. Native drivers can still find their radios. For multiple bladeRFs, configure each with its full serial number.

The driver offers 2 MS/s and 1 MS/s where available. A rate mismatch fails the attempt before recording.

Without an explicit module the recorder saves floating-point samples, eight bytes per IQ pair. At 2 MS/s that needs 16 MB/s before compression. An overflow reports no exact count, so the recorder rejects that attempt rather than marking the recording as complete. The usual clock check still applies.

## Explicit modules

Without a radio list, automatic SoapySDR discovery checks for local bladeRF and HackRF devices. It also checks for local SDRplay devices when [licence acceptance](configuration.md#environment) is set. A radio list limits discovery to the configured entries. No remote endpoint is probed automatically.

Run `airsweeper doctor` first. For HackRF and SDRplay check the sample rates, usable widths and gain stages. Explicit modules other than HackRF must report native CS16 and its full scale. That saves four bytes per IQ pair, half the space of the default bladeRF format.

```toml
[[radio]]
label = "bench"
driver = "soapy"
soapy_driver = "bladerf"
channel = 0
```

You supply any other modules outside the image. Check the installed module name and add it to `allowed_drivers` as well as selecting it. LimeSDR, PlutoSDR and USRP are not proved on hardware.

For SoapyRemote, set a specific endpoint on a trusted network. This example uses a placeholder. Even `doctor` and `plan` can contact the selected server. No network module is selected by default.

```toml
[[radio]]
label = "bench"
driver = "soapy"
soapy_driver = "remote"
allowed_drivers = ["remote"]
device_args = { remote = "<endpoint>", "remote:driver" = "bladerf" }
stream_args = { "remote:mtu" = 1400, "remote:window" = 65536 }
```

[Radio settings](configuration.md) lists the available controls. Scheduled SoapySDR recordings keep the applied settings in `airsweeper:rf_chain` and, when available, the first retained hardware sample index in `core:global_index`. That index is not a UTC timestamp. Cuts and exports omit the receiver settings and hardware index. Gap markers in exports use only relative sample counts, labelled `airsweeper:index_reference = relative`. Keep the original metadata private.

## Aerial power

!!! warning "Check the whole cable first"
    Power on the aerial socket can damage equipment. Leave it off on splitters, shared aerials and direct connections to other receivers. Never combine it with an external power feed. Check the aerial's voltage, polarity and current against the receiver manual. Do not use a driver or stick configured to force power on.

Power is off by default. Check old settings before upgrading: a previously rejected `bias_t = true` can now supply power. Use one dedicated receiver for a compatible active L-band patch. This example uses an invented serial. Replace it with the full 16 hexadecimal digits of your Airspy R2 or Mini, including leading zeroes. Keep the file private.

```toml
[[radio]]
label = "patch"
driver = "airspy"
serial = "00000000000000ab"
bias_t = true
```

The setting follows the receiver, not the frequency. Gain tests, live tuning and unattended recordings can all start reception. Omit `bias_t` to disable it. Automatic discovery cannot enable it. The viewer assignment agent requires power off.

* RTL-SDR accepts power only on a Blog V4 identified by its USB manufacturer and product, with the full serial and direct sampling off. The driver accepts a request but cannot confirm the output.
* Local SDRplay requires the image's checked driver and an explicit `antenna`. Use `"Tuner 2 50 ohm"` on RSPduo (channel 0 in single mode or channel 1 in dual mode), or `"RX"` on RSP1A and RSP1B. Other models and SoapyRemote cannot opt in.
* HackRF and all other drivers refuse power.

`doctor` reports requests but never enables power. The private recording details use `bias_t_requested = true` for an opt-in and `bias_t = true` only after driver acknowledgement. On RTL-SDR they say `bias_t_confirmed = false` instead. Missing details are not evidence of the socket voltage. No driver reply is a voltage measurement.

Each open requests off first. Reception ends with a request to switch off, including after a recording error. If the process is killed or the receiver stops responding, power may remain on. Disconnect the receiver from power before changing cables. A separate hardware check tested reception on an Airspy R2 with a compatible active aerial. The RTL-SDR and SDRplay power checks used stand-ins only. None of these checks measured socket voltage.

## HackRF and SDRplay

The container image built from this checkout includes the patched HackRF module. For local SDRplay, follow [Add the SDRplay API](extra-decoders.md#add-the-sdrplay-api) to supply your own copy of the official kit and read its licence. Install from the local kit with networking disabled. Nothing is installed on the host. Mount the kit read-only and keep the receiving container offline by default. The container does not start the vendor service until you opt in after accepting the licence.

The radio [Compose file](https://github.com/m7kni/airsweeper/blob/main/compose.yml) keeps the system read-only and `/tmp` non-executable. Linux can build the SDRplay module on a `noexec` mount but cannot load it there. If you see `Cannot load SDRplay module`, check the kit library and the receiving service's `tmpfs` list. For the default container user, keep the `/tmp` entry and add this separate entry if missing:

```yaml
- /run/airsweeper-modules:uid=10001,gid=10001,mode=0700,size=8m,exec,nodev,nosuid
```

Recreate the container. The launcher checks that the module loads before starting the service. See the [hardware check](#hackrf-one-and-rspduo-hardware-checks) for what this Compose setup verified.

HackRF is receive only; airsweeper does not transmit. A powered aerial feed can damage another radio on a splitter. Keep aerial power off. On each open, airsweeper asks HackRF and SDRplay to switch it off and checks the reply. If the check fails, reception stops. Do not bypass it.

For HackRF use `driver = "soapy"`, `soapy_driver = "hackrf"` and `allowed_drivers = ["hackrf"]`. The stock SoapyHackRF module can report the requested setting even after a failed write. It is refused. The image's module confirms a successful power-off write through `airsweeper_bias_off_verified`. The receiver keeps the amplifier off and records native CS8, two bytes per IQ pair. A new capture attempt after a driver failure reopens the selected device.

For a local RSPduo single tuner, start with:

```toml
[[radio]]
label = "bench"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
device_args = { mode = "ST" }
gains = { rfgr = 0, ifgr = 40 }
```

Omit `device_args` on other SDRplay models. For SoapyRemote, adapt the [remote example](#explicit-modules) with `driver = "sdrplay"` and `"remote:driver" = "sdrplay"`. The remote host needs the compatible module and vendor service. If the SDRplay worker stops responding, reception fails. A fresh attempt starts a new worker, not the vendor service.

For local and remote SDRplay, use at most 10 MS/s with one tuner or 2 MS/s per tuner with both. An RSPduo advertised 10.66 MS/s but could not activate reception at that rate. If you set a higher `rate_hz`, remove the override or choose a supported rate from `airsweeper doctor`. The 8 MHz single-tuner filter limit is separate from the sample rate.

### HackRF One and RSPduo hardware checks

The drivers remain experimental. Receive-only checks on a signed amd64 image used a read-only container with executable scratch space. Aerial power stayed off on both receivers.

- **HackRF One:** 27 five-second slices, no dropped samples reported and one value at the sample limit.
  The amplifier stayed off.
- **RSPduo, one tuner:** 23 five-second slices at 10 MS/s, no dropped samples reported and 4,882 values at
  the sample limit across six files. Live checks confirmed manual reductions, IF automatic gain control
  (AGC) and band-specific RF steps. A three-second live recording completed in each gain mode. The live
  service refused numeric gain and changes to gain during recording.
- **RSPduo, both tuners:** 2 MS/s per tuner with unequal fixed gain reductions. The same-frequency and
  different-frequency checks each wrote 11 pairs (22 files), recording 10 minutes and 10 seconds per tuner
  in parts of at most 60 seconds. Neither check reported drops, values at the sample limit or gap notes.
  The time between parts was not measured. These were separate captures, not uninterrupted streams.

A separate amd64 check used the supplied Compose recipe with the dedicated 8 MiB executable mount, a
read-only root and non-executable `/tmp`. The container had no network, used USB group access and mounted
the decoder folder read-only with SDRplay licence opt-in. `doctor` found the RSPduo, HackRF and Airspy.
The RSPduo completed three three-second single-tuner captures at 10 MS/s, with aerial power off and no
reported drops or values at the sample limit. With `/tmp` still non-executable and the dedicated mount
removed, startup refused to proceed before opening a device.

These checks did not verify device timestamps, alignment between tuners, SoapyRemote, the Hi-Z input,
other SDRplay models, mode changes in Operations or arm64.

### SDRplay gain reductions

[Remove numeric gain settings before upgrading](configuration.md#upgrade-sdrplay-gain-settings). SDRplay has two controls: `rfgr` selects an RF attenuation step, and `ifgr` sets IF attenuation in whole dB from 20 to 59. More attenuation means less gain. A larger RF step number need not mean more attenuation.

The [RF step table](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/reductions.py) gives approximate attenuation from the SDRplay API 3.15 specification, not calibrated measurements. Available steps depend on the model, input, mode and radio centre frequency. At a band edge, only steps allowed on both sides are available. When more than one row may apply, airsweeper uses only common steps and shows the smaller attenuation estimate. An unknown model offers only step 0. If a step is unavailable when retuning, try step 0 and check the new choices. No step guarantees protection from overload.

With `gain = "auto"`, no fixed `gains` and IF AGC off, an ordinary sweep tries pairs of RF and IF reductions. It favours more attenuation among results within 1 dB of the best signal-to-noise score and reuses the choice for that slice on later visits. It can reject a loud probe even without digital clipping: analogue overload can happen first, and the level check is a heuristic, not proof of overload. If all probes fail, try more attenuation. Explicit stages skip the probes. IF AGC is off unless you set `agc = true`. With it on, specify only `rfgr` or omit `gains` to use RF step 0. The radio then controls IF gain.

On the [Live page](viewer/live.md), set RF and IF attenuation separately, or only RF with IF AGC on. Available RF steps are shown in order of approximate attenuation at the current radio centre. Check the applied values before starting a recording. You cannot change attenuation during a recording or while VFO 2 is active. Changing the reductions in the current band clears the sample history so the next clip does not mix the old and new settings.

### Both RSPduo tuners

Use a local module with dual tuner support. List only the two tuners in the settings file. Give each tuner a different label, its own channel number and both gain reductions. Use the same serial selection, sample rate and filter width. Leave clock and time sources unset. Both tuners must cover the same range to share a sweep.

This example uses invented ranges. Choose ranges you are authorised to record before using `duo.toml`:

```toml
[[radio]]
label = "first"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
device_args = { mode = "DT" }
channel = 0
gains = { rfgr = 1, ifgr = 30 }

[[radio]]
label = "second"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
device_args = { mode = "DT" }
channel = 1
gains = { rfgr = 2, ifgr = 31 }

[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1], [51.0, 51.1]]
seconds = 0.1
```

Check `airsweeper doctor --config duo.toml` for both tuners. Use `record-duo`, not `run` or `record`, so one worker owns both streams:

```sh
airsweeper record-duo --config duo.toml --pass sample --out pairs
```

The tuners take consecutive slices. Both record the last slice if the count is odd. Add `--fixed-hz` with a frequency in Hz to keep tuner 2 there while tuner 1 sweeps. Without viewer control, end the command and start another to change mode.

A pair does not guarantee sample alignment. Without device timestamps the offset between streams is unknown, and the file start times cannot tell you what it is. Without timestamps, only explicit loss reports can mark gaps. No reported gaps does not prove that no samples were lost.

Allow space for both recordings. This command writes outside the catalogue and does not pause at the catalogue disk limit. A lost device ends the command without publishing the unfinished pair. After reconnecting, check `doctor` and start a fresh command. Earlier completed pairs remain in `pairs/pair-*`. Each folder contains separate SigMF files with the settings and known gaps for each tuner. Keep them private. [Import the completed folders](operations.md#import-recordings) to queue analysis, for example `airsweeper import pairs/pair-*`.

### Change RSPduo mode from Operations

You can change mode between visits of one `record-duo` command. This does not start a recording, change the authorised frequencies or restart the container. It needs the viewer and recorder on the same machine. Keep the control folder on a local filesystem, not a network share.

1. In `duo.toml`, set `visits` in the pass to at least two. Give both tuners the same sweep limits. Use at most 2000000 samples per second and a 1536000 Hz filter per tuner.
2. Copy both radio entries to `single.toml`. Keep the labels, device selection and tuning limits. Set both to `device_args = { mode = "ST" }` and `channel = 0`. Set `antenna` on each to the distinct input name the driver reports for that tuner. Check the mapping yourself. For one tuner you can set a higher supported `rate_hz` and `bandwidth_hz` within the [single-tuner limits](#hackrf-and-sdrplay). Passes come only from `duo.toml`.
3. Make an empty folder named `control` with permissions `0700`. Give only the recorder and viewer access, as the same user. For containers mount that directory read-write into both. In the viewer set `AIRSWEEPER_DUO_CONTROL` to its absolute path. Enable editing only for trusted operators. Anyone with viewer write access or write access to the folder can change the next visit.
4. Run the command below. Add `--fixed-hz` if you want to offer a fixed frequency for tuner 2. That also selects fixed mode for the first visit. Otherwise both tuners share the first sweep.

```sh
airsweeper record-duo --config duo.toml --pass sample --out pairs --single-config single.toml --control-dir control
```

In Recordings, choose Operations and refresh radios. Choose one tuner, share the sweep or return to the fixed frequency. The card shows the setting for this visit and any choice for the next, not confirmation from the hardware. No changes are accepted during the final visit. If the recorder is unavailable, check that the command is still running and both processes can use the same folder. Older viewers cannot change the mode.

Import `pairs/single-*` as well as `pairs/pair-*` if you used both modes. The same disk and retry limits apply. Mode changes were tested with invented samples and a driver stand-in, not a real radio.

## Driver references

The interfaces below were checked at these upstream revisions. These references are not downloaded when airsweeper runs. The SDRplay vendor kit is not bundled.

| Interface | Reference revision | Licence of the reference |
| --- | --- | --- |
| SoapySDR C API | [0.8.1](https://github.com/pothosware/SoapySDR/tree/1cf5a539a21414ff509ff7d0eedfc5fa8edb90c6) | BSL-1.0 |
| Airspy library header | [1.0.10](https://github.com/airspy/airspyone_host/blob/229d5a5045b890621cd9cc200a19b1541c6021ae/libairspy/src/airspy.h) | BSD-3-Clause |
| Airspy HF+ library header | [2e2bf92e](https://github.com/airspy/airspyhf/blob/2e2bf92e989fea791f5065caaa1d0a5b9e2c2919/libairspyhf/src/airspyhf.h) | BSD-3-Clause |
| HydraSDR library | [a62d24fc](https://github.com/hydrasdr/hydrasdr-host/tree/a62d24fcbcc4c7c40dd437de5cdc861cef1bed16/libhydrasdr) | BSD-3-Clause and MIT |
| ka9q-python | [dd8507bb](https://github.com/HamSCI/ka9q-python/tree/dd8507bbb6c803a1a122145e413d510fac1c6bd8) | MIT |
| RTL-SDR receiver API | [Osmocom](https://github.com/osmocom/rtl-sdr/blob/797f8143266d983c56d8f35d2d442527529dd8a5/include/rtl-sdr.h) | GPL, separate process |

## Several radios

By default the sweep shares slices among the radios it discovers, using each within its tuning range.

To give radios names, limits or a fixed gain, list them. Once there is a list, only the radios on it are used.

```toml
[[radio]]
label = "roof"
driver = "airspy"
serial = "0123456789abcdef"

[[radio]]
label = "indoor"
driver = "rtlsdr"
low_hz = 400_000_000
high_hz = 1_000_000_000
gain = 28.0
```

`serial` is only needed when two radios have the same driver. The serial number stays in this file: results and exports only carry the label.

## Gain

For [SDRplay](#sdrplay-gain-reductions), the automatic sweep uses separate RF and IF reductions. On other radios with adjustable gain, `gain = "auto"` tries up to six overall settings per slice. It normally chooses the lowest gain within 1 dB of the best signal-to-noise ratio before clipping. For weak signals it takes a middle setting. A strong transmitter close by can still overload it. airsweeper then says "overload" for that slice, because some of what it shows there may not be real.

## Lost samples

A busy computer can lose samples between the radio and airsweeper. The file can still have its full length, but messages that cross a gap are broken and times after it are too early. airsweeper therefore counts the samples against the clock, and takes the driver's own count as well where there is one.

If the shortfall in the file plus the reported drops exceeds 0.1% of the requested samples, airsweeper makes up to three attempts and keeps the best. A loss at or below that limit does not cause a retry by itself. The recording's page still reports counted drops and marks known gaps. "Not checked" means that nobody can say, as with imported recordings and very short ones.

The clock has limits. It cannot tell a gap shorter than about 25 ms from a late block, though many small ones do show in the total. It says nothing about the last second, because the last samples may simply be late. An Airspy's driver counts exactly, so these limits only matter there if the driver is wrong.

Samples wait in memory while the disk is slow, up to 512 MB for each radio. That is about 12 seconds at 10 MS/s. It does not help when the computer is too busy to take samples from the driver in time, which is the more common cause. The Airspy library holds only 8 blocks, about 50 ms at 10 MS/s, and drops what comes after that. What helps:

- Leave the computer enough free memory. A shortage makes every program stall.
- Record first with `airsweeper record`, then run `airsweeper analyse --once`. With several radios run `airsweeper record --radio LABEL` once for each.
- Build the library with a longer queue. Its length is fixed when it is built and must be a power of two. This makes an image that holds 128 blocks, about 0.8 seconds:

```dockerfile
FROM debian:trixie-slim AS airspy
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates cmake gcc git libc6-dev libusb-1.0-0-dev make pkg-config
RUN git clone --depth 1 --branch v1.0.10 https://github.com/airspy/airspyone_host /src
RUN sed -i 's/RAW_BUFFER_COUNT (8)/RAW_BUFFER_COUNT (128)/' /src/libairspy/src/airspy.c && grep -q 'COUNT (128)' /src/libairspy/src/airspy.c
RUN cmake -S /src/libairspy -B /build -DCMAKE_BUILD_TYPE=Release && cmake --build /build && cmake --install /build

FROM ghcr.io/m7kni/airsweeper:main
USER root
COPY --from=airspy /usr/local/lib/ /opt/airspy/
ENV LD_LIBRARY_PATH=/opt/airspy
USER 10001:10001
```

[Choose the image](getting-started.md#choose-the-image) before changing the base image for a different release.

## Aerials

One aerial does not suit the whole range. A signal that is missing may just be outside what your aerial receives. If you change it, sweep again under another pass name and compare.

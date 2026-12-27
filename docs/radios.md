---
description: Which radios work, how they were tested, and how to use several.
kind: reference
reader: operator
---

# Radios

| Radio | `driver` | Slice | Tested |
| --- | --- | --- | --- |
| Airspy R2 | `airspy` | 10 MS/s, 8 MHz used | against a stand-in for the driver library; not yet with a radio |
| Airspy Mini | `airspy` | 6 MS/s, 4.8 MHz used | as above |
| RTL-SDR | `rtlsdr` | 2.4 MS/s, 2 MHz used | against a stand-in for `rtl_sdr`; not yet with a radio |
| bladeRF | `soapy` | 2 MS/s, 1.6 MHz used when available | experimental, generated samples through a stand-in, untested on a real radio |
| None | `synthetic` | 2.4 MS/s | in CI, on every change |

Use `rate_hz` to override the preferred rate. It need not be a listed rate. The clock check can detect a rate error over 10% after four whole seconds of measurements excluding the final second. Shorter recordings may reveal only larger errors.

Airspy and RTL-SDR cover 24 MHz to 1,766 MHz. For other unsupported radios, [import](operations.md#import-recordings) what other programs record as SigMF.

## bladeRF

The image includes the SoapySDR 0.8 bladeRF module only. It receives on channel zero. Run `airsweeper doctor` to see the tuning range and rate. If the radio is missing, check USB permissions for the container user and that the radio's programmable logic (FPGA) is ready. The image does not supply or flash firmware or FPGA images. Outside the container on Debian trixie, install `soapysdr0.8-module-bladerf`.

SoapySDR discovery looks only for bladeRF. With no radio list, `airsweeper doctor` reports discovery failures. Native drivers can still find their radios. For multiple bladeRFs, configure each with its full serial number.

The driver offers 2 MS/s and 1 MS/s where available. A rate mismatch fails the attempt before recording.

The recorder saves floating-point samples, eight bytes per IQ pair. At 2 MS/s that needs 16 MB/s before compression. An overflow reports no exact count, so the recorder rejects that attempt rather than marking the recording as complete. The usual clock check still applies.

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

With `gain = "auto"` the recorder tries up to six settings per slice. It normally chooses the lowest gain within 1 dB of the best signal-to-noise ratio before clipping. For weak signals it takes a middle setting. A strong transmitter close by can still overload it. airsweeper then says "overload" for that slice, because some of what it shows there may not be real.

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

FROM ghcr.io/rknightion/airsweeper:latest
USER root
COPY --from=airspy /usr/local/lib/ /opt/airspy/
ENV LD_LIBRARY_PATH=/opt/airspy
USER 10001:10001
```

## Aerials

One aerial does not suit the whole range. A signal that is missing may just be outside what your aerial receives. If you change it, sweep again under another pass name and compare.

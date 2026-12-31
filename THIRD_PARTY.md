# Third-party software and data

airsweeper itself is under the MIT licence (`LICENSE`). The container image also holds other people's work, which keeps its own licence. The image as a whole is therefore not "MIT".

## Viewer browser bundles

The viewer serves these optional [Grafana Faro](https://github.com/grafana/faro-web-sdk) scripts locally. Each file is the unmodified `dist/bundle` IIFE from the named npm package. Check upstream licences before replacing all three together, verify the SHA-256 values and run `just viewer-check faro faro_delivery`.

| Package | Version | SHA-256 |
| --- | --- | --- |
| `@grafana/faro-web-sdk` | 2.18.0 | `d061461da352f997c4a4c3b035abb19d41e03dc1cad346c9b7a35f89250488c5` |
| `@grafana/faro-web-tracing` | 2.18.0 | `a151e99ace775347d006d53533bfd15d63de8a95ba33962d9d1065469a895498` |
| `@grafana/faro-instrumentation-replay` | 2.18.0 | `d5e05a14196e5184a939da8583a8673b0a3a28329af868b0228eba93a4160b00` |

Faro, OpenTelemetry and web-vitals use Apache-2.0. The SDK uses ua-parser-js 1.0.42 (MIT), not its later major release. Replay includes the Grafana fork of rrweb (MIT) and Microsoft helpers with their notice in the script. See the [licence texts](src/airsweeper/viewer/static/vendor/faro-LICENSE).

## Programs in the image

airsweeper runs these as separate programs, or loads them as separate libraries. The table lists unmodified Debian packages. Their licence texts are in the image under `/usr/share/doc/<package>/copyright`.

| Package | Used for | Licence |
| --- | --- | --- |
| `rtl-sdr`, `librtlsdr0` | RTL-SDR sticks | GPL-2.0-or-later |
| `libairspy0` | Airspy R2 and Mini | BSD-3-Clause and GPL-2.0-or-later parts |
| `libsoapysdr0.8` | bladeRF reception | BSL-1.0 |
| `soapysdr0.8-module-bladerf`, `libbladerf2` | bladeRF module and host library | LGPL-2.1-or-later |
| `libusb-1.0-0` | USB | LGPL-2.1-or-later |
| `libmp3lame0` | MP3 encoder, loaded by FFmpeg | LGPL-2.0-or-later |
| `tini` | starts and stops the program properly | MIT |

`ffmpeg` is built from the unmodified source of the [FFmpeg](https://ffmpeg.org/) release that the `Dockerfile` names. It reads and writes sound files only: MP3, FLAC and WAV, and it can write AAC. It has no video codecs, no network access and none of FFmpeg's GPL or nonfree parts, so it is under LGPL-2.1-or-later. The `Dockerfile` holds the build options, and the licence text is in `/usr/share/doc/ffmpeg/`.

The base is the official Python image on Debian 13, with Debian's own packages and licences.

For the base image, see `debian-sources.tar` on the application release: the Debian source packages of the rows above and the FFmpeg source, in the versions that the image holds.

### Offline decoders built from source

The image checks the source commits and Git trees in the Dockerfile. It installs
the following programs separately from the Python package. The notices are under
`/usr/share/doc/airsweeper/decoders/`.

- `meshcore-phy` builds the soft decision code from
  [MeshCoreSniffer](https://github.com/SarahRoseLives/MeshCoreSniffer/tree/99a0590a6de8873d2622534996ecef2fd25b5b31)
  with the [MIT licence](https://github.com/SarahRoseLives/MeshCoreSniffer/blob/99a0590a6de8873d2622534996ecef2fd25b5b31/LICENSE).
  It uses only the LoRa source and headers, not the application, GUI or radio drivers.
- `decode_acars_apps` uses the shared library from
  [libacars](https://github.com/szpajder/libacars/tree/88402846bd0521627503e13c7c69e513f37979a0).
  The image includes its MIT licence, Rocksoft attribution and the BSD-2-Clause terms
  for the asn1c runtime from the [upstream notices](https://github.com/szpajder/libacars/blob/88402846bd0521627503e13c7c69e513f37979a0/README.md#licenses).
  The build disables zlib, libxml2 and Jansson.

The programs use the base system's dynamic C and maths libraries
([glibc](https://github.com/bminor/glibc/blob/04e750e75b73957cf1c791535a3f4319534a52fc/COPYING.LIB), LGPL-2.1 or later).
The C++ helper also uses libstdc++ and libgcc, under GPLv3 with the
[GCC Runtime Library Exception](https://github.com/gcc-mirror/gcc/blob/0ac2fdf3604123f4fa77a972300cbfc6e5b9bb77/COPYING.RUNTIME).
Debian supplies the installed versions and package notices. Neither helper includes a vocoder.

## Python packages in the image

NumPy and SciPy (BSD-3-Clause, with bundled OpenBLAS and parts of the GCC runtime), Starlette, Uvicorn and Click (BSD-3-Clause), AnyIO and h11 (MIT), idna (BSD-3-Clause), Pillow (MIT-CMU), and Python itself (PSF licence).

For PostgreSQL: Psycopg with its pool (LGPL-3.0-only). Its binary package bundles libpq (PostgreSQL licence), OpenSSL (Apache-2.0), OpenLDAP, Cyrus SASL and MIT Kerberos under permissive licences, and libcrypt and libkeyutils (LGPL-2.1-or-later). They are unmodified, and their source is on the [Python Package Index](https://pypi.org/project/psycopg/). For counting tokens: tiktoken (MIT) and regex (Apache-2.0 and CNRI-Python).

For telemetry: OpenTelemetry and googleapis-common-protos (Apache-2.0) and protobuf (BSD-3-Clause). The two groups share Requests (Apache-2.0), urllib3 and charset-normalizer (MIT), certifi (MPL-2.0) and typing_extensions (PSF-2.0).

Each carries its licence text in its `dist-info` folder.

The optional `archive` extra uses [Apache Arrow](https://github.com/apache/arrow/blob/apache-arrow-27.0.0/LICENSE.txt)
(PyArrow, Apache-2.0) to write and check Parquet. Its wheel includes licences
and notices for its bundled libraries. The [Zstandard library](https://github.com/facebook/zstd/blob/dev/LICENSE)
uses the BSD licence. Archive export does not install a database extension.
The separate analytics test runs the upstream [pg_duckdb](https://github.com/duckdb/pg_duckdb/blob/v1.2.3/LICENSE)
image. Both the extension and [DuckDB](https://github.com/duckdb/duckdb/blob/main/LICENSE)
use the MIT licence. Neither is bundled in the application image.

## Offline map

The viewer ships the unmodified main and worker modules from [MapLibre GL JS 6.23.1](https://github.com/maplibre/maplibre-gl-js/releases/tag/v6.23.1) (BSD-3-Clause). The release archive `dist.zip` has SHA-256 `d53d30e7a87847a9a68e9ec5fe6cdfe23e9432bd73c6c4e4612366f905b19acd`. The [notices](src/airsweeper/viewer/static/vendor/maplibre-LICENSE) include the licence texts for code in both source maps, using the release lockfile for versions and the upstream licence files for terms. For MLT we use the MIT option. No map data ships with the viewer.

## Decoder bundle in the image

[Download the corresponding source for set 20261231-7](https://github.com/m7kni/airsweeper/releases/tag/decoder-sources-20261231-7)
for Linux amd64 and arm64. Use the attached tar file, not GitHub's automatic
source snapshot or `debian-sources.tar`. The [decoder notices and source map](deploy/decoder-sources/notices/README.md)
explain how to check the archive and find the licences, changes and build instructions.
The image licence label summarises principal terms across separate components.
It does not list every file licence or apply every term to every program.

The image copies the programs into `/opt/decoders` with their own Ubuntu runtime.
The sensor reader `rtl_433` replaces Debian's program and omits OpenSSL.
`ffmpeg-video` is a GPL build, separate from the LGPL audio build above.
SatDump uses Debian's Roboto Medium (Apache-2.0) instead of the patched font.
The [voice builds](deploy/decoder-sources/notices/README.md#voice-programs)
replace four GPL v2 only D-STAR files and omit the restricted TETRA tables.

## Decoders supplied by the operator

Run `airsweeper decoder-programs list` to check exclusions and local additions.
The image omits `ardopcf` because redistribution rights for parts of the FFT port
and web server are unclear. The reference `dsd-neo` includes BCH code with a
commercial use restriction. See the [component terms](deploy/decoder-sources/notices/README.md#left-out).
Only supply a trusted build if you have the rights you need. Mount the folder
read-only at `/decoders`. A version match does not establish permission to use
or distribute a program.

The following three programs also run outside the supplied set. See the [local build recipes](docs/operator-decoders.md)
for pinned sources, dependency checks and the reader's choice of program.

- Redsea has an [MIT licence](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/LICENSE),
  ISC notices in [the main program](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/src/redsea.cc)
  and [input header](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/src/io/input.hh),
  and a [BSD-3-Clause iconvpp wrapper](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/ext/iconvpp/iconv.hpp).
  Its dependencies include [liquid-dsp](https://github.com/jgaeddert/liquid-dsp/blob/edae350e2973d706620608c7aeee7a91ca792219/LICENSE)
  (MIT) and libsndfile. These builds can include speech codecs.
- ft8_lib has an [MIT licence](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/LICENSE)
  and includes [KISS FFT](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/fft/kiss_fft.c)
  (BSD-3-Clause). Redistribution rights for the adaptation in
  [the CRC implementation](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/ft8/crc.c)
  have not been established here.
- FreeDV RADE [links neural vocoders into the library](https://github.com/freedv/rade_c/blob/e60b1b3dea671853856b3c95f2b965c293f888a2/src/CMakeLists.txt).
  The [upstream licence notes](https://github.com/freedv/rade_c/blob/e60b1b3dea671853856b3c95f2b965c293f888a2/README.md#licence)
  require binary distributors to include both the BSD-2-Clause notice for rade_c
  and the BSD-3-Clause notice for Opus.

## Optional noise reduction

The operator can fetch [Ceva DPDFNet2 weights](https://huggingface.co/Ceva-IP/DPDFNet)
and install the [DPDFNet runtime](https://github.com/Ceva-IP/DPDFNet) separately.
Both use the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).
Neither ships with airsweeper.

## Optional waveform comparison

`just setup-waveform` installs a separate CPU environment from `tools/waveform/requirements.lock`. It is not in the image. The fitted projection in this repository comes from invented signals, not a downloaded model.

- [ONNX Runtime 1.32.0](https://github.com/microsoft/onnxruntime/tree/v1.32.0), MIT
- [NumPy 2.5.5](https://github.com/numpy/numpy/tree/v2.5.5), BSD-3-Clause
- [FlatBuffers 26.12.11](https://github.com/google/flatbuffers/tree/v26.12.11), Apache-2.0
- [packaging 26.4](https://github.com/pypa/packaging/tree/26.4), Apache-2.0 or BSD-2-Clause
- [Protocol Buffers 7.37.1](https://github.com/protocolbuffers/protobuf/tree/v37.1), BSD-3-Clause

## Data

| Data | From | Terms |
| --- | --- | --- |
| `data/packs/uk/register.csv.zst` | Ofcom, Wireless Telegraphy Register | Open Government Licence v3.0. Cut down and changed: see `data/packs/uk/NOTICE.md` |
| `data/packs/uk/allocations.json` | Ofcom, UK Frequency Allocation Table | used with the notice in the file |

## Knowledge

Detectors were written from published standards and descriptions. Where a value could only be found in another open decoder, the docstring of that module names it. No code was copied from those decoders.

## Other offline builds

These upstream notes are for operators choosing their own builds. They do not
identify the versions or terms of the [decoder bundle in the image](#decoder-bundle-in-the-image).
The Linux launcher source in `tools/dsd-pool.cpp` is ISC. Linking it with
unpatched DSD-FME objects can combine GPL v2 only D-STAR code with GPL v3
error correction. Do not assume the result can be redistributed.

| Program | Purpose | Upstream terms |
| --- | --- | --- |
| [dsd-fme](https://github.com/lwvmobile/dsd-fme/blob/audio_work/COPYRIGHT) | Digital voice, call WAVs and frame dumps | ISC and GPL-2.0 for the named D-STAR files. See upstream for the other components of a particular build. |
| [dsd-neo](https://github.com/arancormonk/dsd-neo/blob/main/COPYRIGHT) | Optional separate Fusion voice reader | GPL-3.0-or-later for project contributions. See upstream notices for component terms. |
| [mbelib](https://github.com/lwvmobile/mbelib/blob/master/COPYRIGHT) | IMBE and AMBE vocoder used by dsd-fme | ISC. The [patent notice](https://github.com/lwvmobile/mbelib/blob/master/README.md) advises checking restrictions on compiled code before building or using it. |
| [mbelib-neo](https://github.com/arancormonk/mbelib-neo) | AMBE and IMBE synthesis in the separate local decoder | GPL-2.0-or-later contributions and retained ISC notices. See upstream for the patent review and TETRA table restrictions. The image uses a trimmed static build, not the full upstream library. |
| [Codec2](https://github.com/drowe67/codec2) | M17 voice, optional FreeDV modem test | LGPL-2.1 |
| [multimon-ng](https://github.com/EliasOenal/multimon-ng) | Optional external POCSAG and FLEX_NEXT reader | Check file headers as well as COPYING. FLEX_NEXT requires GPL-3.0-or-later. |
| [FFmpeg](https://ffmpeg.org/legal.html) | Audio encoding | LGPL-2.1 or later, or GPL depending on the build. Check the configuration and the external libraries in the installed version. |
| [dumpvdl2 2.7.0](https://github.com/szpajder/dumpvdl2/tree/v2.7.0#license) | Offline VDL Mode 2 burst lengths | GPL-3.0-or-later |
| [dumphfdl 1.7.0](https://github.com/szpajder/dumphfdl/tree/v1.7.0#license) | Offline HF data link bit rates | GPL-3.0-or-later |
| [acarsdec 4.7](https://github.com/f00b4r0/acarsdec/tree/v4.7#license) | Offline ACARS levels and error counts | GPL-2.0-only |
| [readsb 3.16.23](https://github.com/wiedehopf/readsb/blob/v3.16.23/LICENSE) | Offline Mode S frames | GPL-3.0-or-later, with retained component notices |
| [wmbusmeters 3.0.0](https://github.com/wmbusmeters/wmbusmeters/blob/3.0.0/LICENSE) | Optional local medium lookup for one clear wireless M-Bus telegram | GPL-3.0-or-later ([source notice](https://github.com/wmbusmeters/wmbusmeters/blob/3.0.0/src/config.cc)) |
| [welle-cli 2.7](https://github.com/AlbrechtL/welle.io/blob/v2.7/src/welle-cli/welle-cli.cpp) | DAB service counts only | GPL-2.0-or-later |
| [iridium-sniffer](https://github.com/alphafox02/iridium-sniffer/tree/727c1e9dbe0198a2f41659dea3da6e91ce7c764d#license) | Broadcast extraction for iridium-toolkit. Build with `ENABLE_VOICE=OFF` | GPL-3.0-or-later, excluding the optional AGPL voice codec |
| [inmarsat-sniffer](https://github.com/alphafox02/inmarsat-sniffer/tree/015c64dab8f496f3f5fe8b04360c3956ebe334b6#license) | Public SafetyNET header measurements | GPL-3.0-or-later, with MIT DSP code |
| [SatDump](https://github.com/SatDump/SatDump) | Optional weather imagery, ORBCOMM STX and Inmarsat-C demodulation | [GPL-3.0](https://github.com/SatDump/SatDump/blob/master/LICENSE) |
| [gr-satellites](https://github.com/daniestevez/gr-satellites) | Optional SatYAML telemetry deframers | GPL-3.0 |
| [gr-iridium](https://github.com/muccc/gr-iridium) and [iridium-toolkit](https://github.com/muccc/iridium-toolkit) | Optional broadcast signalling extraction | GPL v3 in the gr-iridium project manifest, GPL-3.0-or-later on the C++ blocks. The toolkit uses BSD-2-Clause with file exceptions. |
| [radiosonde_auto_rx](https://github.com/projecthorus/radiosonde_auto_rx) and [RS](https://github.com/rs1729/RS) | Separate radiosonde decoders. The IQ adapters use `imet4iq`, `imet54mod`, `lms6Xmod` and `meisei100mod` from [auto_rx 1.9.1](https://github.com/projecthorus/radiosonde_auto_rx/blob/v1.9.1/LICENSE) | GPL-3.0 |
| [LAME](https://lame.sourceforge.io/) | MP3 encoder used by FFmpeg | LGPL |

A copyright licence alone does not establish permission to use patented technology in every jurisdiction. Check the applicable rights for both supplied and local decoder and codec builds. The public image makes no assumption about patent expiry.

Wire formats follow the references in the four-level FSK and HDLC detectors, the [M17 specification](https://spec.m17project.org/files/M17_spec.pdf), and the [APRS specification](https://www.aprs.org/doc/APRS101.PDF). For interoperability the reader also uses the published X2 sync patterns and output formats of dsd-fme and the YSF report format documented by [YSFGateway](https://github.com/g4klx/YSFClients/blob/master/YSFGateway/GPS.cpp) (GPL-2.0 or later). Those format references do not describe the separate decoder builds.

### Operator build of standalone DSD-neo on Linux

Keep this build outside the airsweeper checkout and image. The example below uses a
different revision from the excluded reference build. These are source pins,
not permission to distribute a build. Read the [DSD-neo licensing review](https://github.com/arancormonk/dsd-neo/blob/13b014fbd62c0a6e4a2d26e888c085f89e3a7bea/legal/status.md)
and [mbelib-neo licensing review](https://github.com/arancormonk/mbelib-neo/blob/4fd42bd0fe379c4cbef8ab7b5a8b6a06c5e11385/legal/status.md)
first. Both leave questions open, including permission to redistribute the TETRA tables.
Check patent rights separately. Stop if you cannot establish the rights you need.

1. Use clean local source trees. Check `git rev-parse HEAD` against the revision in
   each link below. Keep the upstream dependency pins, including the shared
   [pffft-neo revision](https://github.com/arancormonk/pffft-neo/tree/e8596da7ce2b28b325b3224bf95bcf88427aefbb).
2. Build [mbelib-neo 2.6.16](https://github.com/arancormonk/mbelib-neo/blob/4fd42bd0fe379c4cbef8ab7b5a8b6a06c5e11385/docs/source-build.md)
   first. Use the release build in the [DSD-neo build guide](https://github.com/arancormonk/dsd-neo/blob/13b014fbd62c0a6e4a2d26e888c085f89e3a7bea/docs/build-installation.md#build-mbelib-neo)
   with a new private install prefix, not a system library directory.
3. In that DSD-neo revision, follow the guide's offline build instructions with
   the `dev-release` preset. Set `CMAKE_PREFIX_PATH` to the private prefix and
   `CMAKE_INSTALL_RPATH` to its installed library directory. The reader starts
   with a clean environment, so a library path exported in your shell is not enough.
   Install into the same prefix and put its `bin` directory on the reader's `PATH`.

This builds the separate Fusion reader, not a core for `dsd-pool`. It does not
replace the existing FME build. The [upstream replay format](https://github.com/arancormonk/dsd-neo/blob/13b014fbd62c0a6e4a2d26e888c085f89e3a7bea/docs/iq-capture-replay.md)
describes a whole channel, not a guarantee that every transmission is clear.
The TETRA signalling reader does not send recordings to this program.
The build instructions were checked against upstream documentation only.
The local compile test uses stand-in headers, not an installed vocoder.

## Private satellite and balloon readers

These optional programs run as separate processes. Use private database output. Frame decoders that return no sample clock mark their time as the start of a window. An event index keeps separate reports at that time. The homing sweep is a measurement. Only a checked position goes into the position table.

For telemetry set `SATELLITE_NORAD` to the orbital catalogue number. Set `SATELLITES_PYTHON` if the Python interpreter with gr-satellites differs from the system interpreter. The reader disables telemetry submission. It trusts the installed AX.25, GEOSCAN and USP frame checks only when the selected transmitter definitions agree. USP requires Reed-Solomon decoding and a valid inner AX.25 header. A USP profile with 1200 baud retries at 300 Hz deviation with automatic gain control if the default run returns no bytes. Supply a Doppler-corrected cut when the frequency changes during the pass. Other KISS frames give a length measurement only.

For ORBCOMM and weather imagery, the reader uses the SatDump 2.0 `satdump pipeline` command by default.
If your SatDump 1.x build takes the pipeline name directly after `satdump`, set `SATDUMP_PIPELINE_STYLE=direct`
in the reader's environment. This setting does not change the Inmarsat-C module commands.
A failed pipeline is reported as an error, not as a window with no detections.

For pictures set `SATDUMP_PICTURES` to a directory accessible only to you. Choose the SatDump pipeline with `SATDUMP_WEATHER` if the default Meteor profile does not fit. The file reader expects a tuned pass. It indexes PNG products alongside consecutive transfer frames. No receiver position is needed by these readers.

For ORBCOMM tune one STX link. The automatic SatDump splitter requires live input. For Inmarsat-C tune a standard C downlink. The reader stops at the bulletin board. For Iridium centre the cut at 1624.5 MHz and make the toolkit parser available through `IRIDIUM_PARSER`. Tune a narrow simplex cut at 1626.104167 MHz for time and location signalling. The reader checks the downlink access word and header and requires the toolkit to recognise the plane and all spreading sequences without correction. Only broadcast and timing fields are retained.

Set `AUTORX_DIR` if the balloon decoders are outside the executable search path and the standard auto_rx installation. The telemetry object keeps the original JSON fields, including calibration, auxiliary measurements and firmware-specific values.

# Decoder notices and source map

[Download the corresponding source for the 23 programs in set 20261231-7](https://github.com/m7kni/airsweeper/releases/tag/decoder-sources-20261231-7).
The same archive covers Linux amd64 and arm64. The release README gives the
input image digests for both. The [inventory](../manifest.toml) lists the
programs, exclusions and package versions.

1. Save `decoder-sources-20261231-7.tar`, `README.md` and `SHA256SUMS` in an
   empty directory. Run `shasum -a 256 -c SHA256SUMS` there before extracting
   the tar file. The automatic GitHub source archives are not substitutes.
2. Read `index.json` for the file hashes and `inputs/decoder-build.md` for
   the changes, build commands and installation steps. `inputs/` holds
   upstream archives, patches, helper sources and notices. Look for package
   notices by architecture, for example `arm64-libavcodec62-copyright`.
   `ubuntu/` holds the matching distribution sources.
3. Keep the full notices with the programs and the source available for as
   long as you offer the image. The terms below distinguish the combined
   programs from individual files. They do not replace the original grants,
   credits, exceptions or patent warnings.

## Collect the notices

Use the release inventory for the selected programs and runtime packages on
**each** architecture. For every selected program and the shared `bundle` row,
read [notice inputs](notice-inputs.json). The values are SHA-256 hashes of
notice bytes, not executables. `local` files are here. For `external` files use
[these retrieval instructions](external-notices.json). Keep a single copy of
shared files. The `ardopcf` row is evidence for an exclusion, not a selection.

1. For `bundle_member`, take the named file from each verified offline notice
   export. Check both copies against the pin and each other. Stage one copy
   under its notice name in `external`. Do not fetch these entries over the
   network. The Debian URL is for independent verification.
2. For the other entries read `url` as data. Replace `{arch}` with `amd64` or `arm64` and `{version}`
   with the `gnuradio` binary version in that architecture's release inventory.
   For an archive, verify its `sha256` (by architecture for a Debian binary package), then read
   `member` from the tar archive or the package's data archive. No installation
   or source execution is necessary.
3. Where present, take `bytes` as a zero-based range, start included and end
   excluded. For `join_cpp_strings` only, replace each pair of double quotes
   separated by whitespace with nothing and append one LF. Otherwise keep bytes
   unchanged, including line endings.
4. Check the result against the program's external hash. Stop on an absent file
   or a mismatch. Keep original attributions, including public contact details
   in the retrieved notices. Do not replace them with this summary.

Also retain the original headers, any required prominent credits and the
package notices below. The common [GPL v2](GPL-2.0), [GPL v3](GPL-3.0),
[LGPL v2.1](LGPL-2.1) and [Apache 2.0](Apache-2.0) texts are not substitutes
for individual copyright notices.

## Package inputs

Use the [Ubuntu snapshot](https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/dists/resolute/InRelease)
for `resolute`, `resolute-updates` and `resolute-security`. For each inventory
entry check the signed index, binary name and version, source name and version,
archive hashes and patches. Copy `usr/share/doc/<binary-package>/copyright`
from that package, resolving documentation links to their targets. Include
all referenced `usr/share/common-licenses` texts. Cover loaders, libraries,
plugins, Python modules and data, not just direct dependencies. Do not infer
arm64 coverage from amd64 or use the Debian base image's notices.

The retrieval map covers the separately identified package inputs below and
JS8Call. It does **not** replace collecting the whole runtime. Reconcile both
package inventories with the files actually copied, including programs moved
out of their package directories. The seven package copyright files matched
across architectures. The `atest`, `ffmpeg` and `js8` members matched the
respective supplied executable hashes on both. The other package notices
identify source terms, not proof of how local builds were made.

| Program or library | Source and changes | Terms and notices |
| --- | --- | --- |
| `atest` | `direwolf` 1.8.1+dfsg-2, unmodified package executable | GPL-2.0-or-later. Keep the BSD alternatives, LGPL and NGA notices. Use the GPL option for dual-licensed string routines. |
| `ffmpeg-video` | `ffmpeg` 7:8.0.1-3ubuntu2, renamed executable | `ffmpeg-copyright` identifies the default binaries as GPL-2.0-or-later. Its GPL-3.0-or-later note concerns the extra library flavour and HTML documentation. This set uses `libavcodec62` and `libavfilter11`, not the extra packages. Keep their notices and the codec package terms, separate from the LGPL audio build. |
| `fldigi-benchmark` | `fldigi` 4.2.10-1, benchmark enabled, flarq disabled. Qualify unqualified `ofstream` as `std::ofstream` in `src/misc/benchmark.cxx`. | GPL-3.0-or-later and public domain parts. Supply the exact edit and distribution patches. An X server is not part of this source. |
| GNU Radio | `gnuradio` series 3.10, release 12.0, package revision 6 for both radio modules | GPL-3.0-or-later with LGPL, BSD, CC0 and other file terms. Keep the installed split packages' notices. |
| Codec 2 | `codec2` 1.2.0-4, `libcodec2-1.2` | The grant under `LGPL-2.1` in `libcodec2-1.2-copyright` allows later versions (LGPL-2.1-or-later). Both KISS FFT and JMV retain BSD-3-Clause notices. |
| LAME | `lame` 3.101~svn6525+dfsg-2ubuntu0.1, `libmp3lame0` | LGPL-2.0-or-later overall. The package marks `libmp3lame/fft.c` GPL-1.0-or-later. Check the linked code before treating the whole library as LGPL. |

The runtime notices also cover FFTW (GPL-2.0-or-later), SoapySDR (BSL-1.0),
libsndfile (LGPL-2.1-or-later with file exceptions), VOLK (LGPL-3.0-or-later),
zlib (Zlib) and the GCC runtime
(GPL-3.0-or-later WITH GCC-exception-3.1 for files carrying the exception).
Use the package notices for the other file terms. For example, GNU Radio's
LGPL-3.0-or-later entry covers two development files, not the runtime as a whole.

Both builds compile Codec 2 and LAME separately with signed `char` and
floating-point contraction off. Match the actual shared objects, not just their
names. Supply those build commands and source packages. Keep LGPL libraries
replaceable or provide the required relinking material. Check the terms of each
linked program, not just the process that starts it.

## Other source inputs

Supply `decoder-build.md` with the source changes. The original patch digests
below identify the build inputs. `decoder-build.sha256` identifies the cleaned
release patches, not those original bytes. Check the resulting files against
`decoder-patched.sha256`.
Build records and original inputs identify the supplied arm64 `satframe` and
`tetrapol_dump` from earlier compilations. The base was not pinned. The original
`satframe.cpp` lacked the first SPDX comment line. Fresh builds gave different
hashes. Use the inventory to identify the binaries, not a byte-for-byte rebuild.

| Program | Source, changes and terms |
| --- | --- |
| `dfm09mod`, `m10mod`, `m20mod`, `rs41mod` | [radiosonde_auto_rx 1.9.0](https://github.com/projecthorus/radiosonde_auto_rx/blob/53d03c72ad18ce4357c0cedd1f4acf2bf1efb36e/README.md) specifies GPL-3.0-only (no later version stated). These are the four `demod/mod` targets, not the uploader or a grant over telemetry data. |
| `leandvb` | [LeanSDR](https://github.com/pabr/leansdr/blob/e6416aa323fdfa553b7cb1420c3291acaeb7b65a/src/apps/leandvb.cc), GPL-3.0-or-later. Build version string `e6416aa`. |
| `multimon-ng` | [COPYING](https://github.com/EliasOenal/multimon-ng/blob/0722194b7739748e49f18ac1fc76f236d4ca390d/COPYING) contains GPL v2, but [FLEX](https://github.com/EliasOenal/multimon-ng/blob/0722194b7739748e49f18ac1fc76f236d4ca390d/demod_flex.c) and [FLEX_NEXT](https://github.com/EliasOenal/multimon-ng/blob/0722194b7739748e49f18ac1fc76f236d4ca390d/demod_flex_next.c) require v3 or later. Use v3 with the v2-or-later code. Include [cJSON](cJSON-MIT). SDL3 disabled. |
| `tetrapol_dump` | [tetrapol-kit](https://github.com/TenGbps/tetrapol-kit/blob/8378fec8d0e8555c8604714e78f177e2e728db99/README) points to GPL v2 in COPYING. Use GPL-2.0-only, not an inferred later version. `tetrapol.patch` (original SHA-256 `ff2b0a396fde789c4c002cae7666bce53193425fd856d56d91a1c47932361a7b`) changes feature macros in CMake and four test files. |
| `iridium-parser.py` | [iridium-toolkit](https://github.com/muccc/iridium-toolkit/blob/88881243cf5f60f1e9625ab1bee7853a791c4285/README.md#license), [BSD-2-Clause](iridium-toolkit-NOTICE). The recipe copies all top-level Python files. Keep the public domain headers in `reedsolo.py` and `reedsolo6.py`. |
| `iridium-extractor` | The [gr-iridium manifest](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/MANIFEST.md) declares GPL-3.0-only for the project, including the script and flowgraph. Keep the GPL-3.0-or-later notices in [CMake](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/CMakeLists.txt) and [C++ blocks](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/lib/fft_channelizer_impl.cc). Record the installed interpreter change to `/usr/bin/python3`. |
| `gr_satellites` | [gr-satellites](https://github.com/daniestevez/gr-satellites/blob/4210dc45c9725e30d8f612eeec614f3f353cd09c/debian/copyright) uses GPL-3.0-or-later with component terms. Change the installed interpreter to `/usr/bin/python3`. Keep the MIT notices for `lib/randomizer.c` and [SoftwareMill](SoftwareMill-MIT) in `python/pwsat2_submitter.py`, LGPL-2.1-only for `lib/libfec` and `lib/viterbi.*`, Apache 2.0 for `lib/viterbi/`. |
| `jt9`, `wsprd` | [WSJT-X](https://github.com/WSJTX/wsjtx/blob/ccdfaf3c1c109010d15399674ce278167cfde848/debian/copyright.in), GPL-3.0-or-later. Keep the [BSD-2-Clause header notice](fftw3-header-BSD) for `lib/wsprd/fftw3.h` separately from the FFTW library. Display `wsjtx-NOTICE` from the copyright dialogue prominently in derivative works. |
| `js8` | [Debian JS8Call snapshot](https://snapshot.debian.org/archive/debian/20240321T160517Z/pool/main/j/js8call/js8call_2.2.0+ds-5.dsc), binary 2.2.0+ds-5+b1, source 2.2.0+ds-5 including Debian changes. Unmodified `usr/bin/js8`. `js8call-copyright` gives GPL-3.0-or-later for the project and GPL-3.0-only for `lib/*`. Keep its own prominent WSJT-X and JS8Call attribution for derivative works and the file exceptions. Do not substitute the newer WSJT-X notice. |
| `js8py` | [JS8Py](https://github.com/jketterl/js8py/blob/f7e394b7892d26cbdcce5d43c0b4081a2a6a48f6/debian/copyright), GPL-3.0-or-later. Keep the JS8Call source and notice too. Match both installed module trees and Python environments separately. |

The [JS8Py map generator](https://github.com/jketterl/js8py/blob/f7e394b7892d26cbdcce5d43c0b4081a2a6a48f6/build-jsc-map.py)
reads `jsc_map.cpp` from JS8Call. The file in `js8call_2.2.0+ds.orig.tar.xz`
(SHA-256 `9a73458dfe2515eb793f04221ed14bbb3ba83e0c2cd8bbe6cb06ca7dd7b56b18`)
reproduces the pinned `jsc_map.pickle`: 262144 entries, pickle protocol 4,
SHA-256 `4dc4fe0d32dd1245453b6f99c4524cc43c1a59ba6a3a191348dda7a9a2d9f6bc`.
This checks the upstream map, not either installed environment.

### Voice programs

Use GPL v3 for the patched `dsd-fme`, `dsd-fme-neo` and `dsd-pool` combinations.
The [DSD-FME terms](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/COPYRIGHT)
include ISC and identify four GPL v2 only files. Delete `src/dstar_header.c`,
`include/dstar_header.h`, `include/descramble.h` and `include/fcs.h` before
applying the release patch. The original `fme-dstar-header.patch` (SHA-256
`dad131fa6c47164a78804041062259f1847a2eb032598d61b6e0444ae521f060`)
included those deletions. Its replacement reader derives from this project's
[MIT](airsweeper-MIT) code. [fec.c](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/src/fec.c)
names version 3 and ends the clause with an unfinished “or”. Do not infer
permission for later versions. Use GPL-3.0-only for the combination and retain
the GPL-3.0-or-later terms in [rs-12-9.c](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/src/rs-12-9.c).
Do not substitute an unpatched executable.

- All three use [mbelib](https://github.com/szechyjs/mbelib/blob/9a04ed5c78176a9965f3d43f7aa1b1f5330e771f/COPYRIGHT)
  ([ISC](mbelib-ISC)). Keep the patent warning in `mbelib-README`, also for
  SatDump. Check codec patent restrictions separately from copyright.
- The two relinks add a symbol-renamed static [mbelib-neo](https://github.com/arancormonk/mbelib-neo/blob/9366601040556d1ccd65996ba98343bcc7971065/README.md#license)
  (GPL-2.0-or-later with inherited ISC). Omit `src/tetra` from distributed
  source and remove its CMake inputs before compilation. The [ETSI notice](https://github.com/arancormonk/mbelib-neo/blob/9366601040556d1ccd65996ba98343bcc7971065/LICENSES/LicenseRef-ETSI-EN-300-395-2-data.txt)
  does not grant permission for those tables. Do not supply the full upstream
  archive or `libmbe-neo.so.2`. Keep the GPL v3 or later terms of the source-only
  OP25 patch. Supply [pffft-neo](https://github.com/arancormonk/pffft-neo/tree/e8596da7ce2b28b325b3224bf95bcf88427aefbb)
  (GPL-2.0-or-later and inherited BSD-3-Clause terms) with both third-party notices.
- Supply the [exact helper sources](https://github.com/m7kni/airsweeper/tree/f5b8e591828e6055c6c1a96b4d7ee48f521da9df/tools):
  `build_voice.py`, `build_dsd_pool.py`, MIT bridges `fme.c` and `neo.c`,
  and the ISC wrapper `dsd-pool.cpp` (SHA-256
  `a13c4b14d2c8b5a215bb7a6fb5d5e8a8370f28abe739f6a3eeda79f8bca61ef5`).

### Sensor decoder

`rtl_433` replaces the distribution program in this set. The build uses
`ENABLE_OPENSSL=OFF` on both architectures. Verify neither OpenSSL library
is linked. Use GPL-2.0-only for the combination of GPL-2.0-or-later code and the
GPL v2 option in the [Mongoose header](https://github.com/merbanan/rtl_433/blob/c7b4bc9a4bd333b304b8cf8f92625f74a63ae9de/include/mongoose.h).
Retain both entire Mongoose files, including the BSD-3-Clause notice and Cesanta's
Apache 2.0 sections in the [amalgamation](https://github.com/merbanan/rtl_433/blob/c7b4bc9a4bd333b304b8cf8f92625f74a63ae9de/src/mongoose.c),
and the [microtar MIT notice](microtar-MIT). This relies on the upstream
whole-file GPL option, not an assumption that Apache 2.0 and GPL v2 are
generally compatible. Do not substitute a build linked with OpenSSL.

### SatDump and satframe

[SatDump 2 alpha](https://github.com/SatDump/SatDump/blob/9fee0793c7d42bea2d401d330422e18c33c126fa/LICENSE)
uses GPL-3.0-only. The build forces the version fallback and pins `9fee079` in CMake.
The project's `satframe.cpp` in the build inputs is [MIT](airsweeper-MIT) (SHA-256 `ffe50d2ea2ad1d21f84b9a2e5d4f4c3407c4b4a13b8b5da2f8d37acf99f474f4`).
Use GPL v3 for the combination with `satdump_core`. Retain both link commands:
the separate arm64 link permits unresolved shared-library symbols.

Start with `satdump-debian-copyright` for [the Debian baseline](https://github.com/SatDump/SatDump/tree/6e4757c31e812395f0ac32de74e758876d3cadf0),
not as a grant for the later tree. The later tree adds 239 files, removes 50
and changes 269 at the same paths. Check the installed plugins and resources,
including libacars, ASN.1, CharLS, OpenJPEG, DecompWT, maps and data, against
their actual notices. The Debian inventory explicitly excludes the [embedded
mbelib](https://github.com/SatDump/SatDump/blob/9fee0793c7d42bea2d401d330422e18c33c126fa/plugins/inmarsat_support/aero/mbelib/COPYRIGHT).
The Inmarsat plugin compiles it even without audio output. Keep its own ISC
notice and patent warning. Both match the stand-alone mbelib inputs.

The four new `src-core/libs` directories have separate terms. Retain
[muParserX BSD-2-Clause](satdump-muparserx-BSD) from `mpDefines.h`,
[MQTT-C MIT](satdump-mqttc-MIT) from `mqtt.c`, [Boost 1.0](satdump-libintl-tiny-BSL)
from `libintl-tiny/libintl.cpp` and [fkYAML 0.4.3 MIT](satdump-fkyaml-MIT)
from [the upstream licence](https://github.com/fktn-k/fkYAML/blob/v0.4.3/LICENSE.txt).
Include `satdump-fkyaml-NOTICE` too: the bundled `node.hpp` has a later
copyright year. Keep the other core library licences and source headers, including the
BSD-2-Clause notices for muParser and libaec, the MIT notice for miniz and
`bzip2-1.0.6` for bzlib.

**Font replacement, 31 December 2026.** Exclude all upstream fonts, including
`resources/fonts/font.ttf`, the window themes and the icon from the distributed
SatDump source and payload. The installed `resources/fonts/font.ttf` is a
renamed copy of `usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Medium.ttf`
from Debian `fonts-roboto-unhinted` version `2:0~20170802-4`, architecture `all`.
Its SHA-256 is `7984aafeaf437899ce89b251d2875fc5048cb7d290152eac070239cca7ff726c`
on both architectures. This is a resource change, not a decoder rebuild.

Supply the plain font or its [Debian source](https://deb.debian.org/debian/pool/main/f/fonts-roboto/fonts-roboto_0~20170802-4.dsc).
The font is copyright 2015 Google Inc., [Apache 2.0](Apache-2.0). The Debian
copyright file separately covers `third_party/spiro` (GPL v2 or later) and
`debian` (GPL v3 or later). Keep `roboto-copyright` and `satdump-CHANGES`
unchanged. Preserve the `bundle-sources/roboto/copyright` and
`bundle-sources/satdump/CHANGES` layout in the image so the change notice's
relative reference still works.

## Left out

- `ardopcf`: the [MIT grant](ardop-MIT) excludes external libraries. Credit
  Murphy McCauley and Don Cross for the [FFT](https://github.com/pflarue/ardop/blob/96dec85fc96d7e6d3dd90379fd809ba6cf83b6cc/src/common/FFT.c).
  Its note quotes an attribution request, not a clear grant for the whole port.
  Confirm redistribution of that port and `lib/ws_server`. Preserve Simon
  Rockliff's name in the [Reed-Solomon header comment](https://github.com/pflarue/ardop/blob/96dec85fc96d7e6d3dd90379fd809ba6cf83b6cc/lib/rockliff/rrs.c),
  the [HIDAPI original terms](hid-original), [RawHID notice](RawHID-NOTICE)
  and [zf_log notice](zf_log-MIT) with their respective sources.
- `dsd-neo`: its [BCH terms](https://github.com/arancormonk/dsd-neo/blob/56d5405c2af950d1ed4210a639c648fbb45b15b5/LICENSES/LicenseRef-BCH3-Noncommercial.txt)
  require written permission for commercial use, including modifications.
  An unrestricted GPL distribution cannot impose that condition. This is not
  the `dsd-fme-neo` relink above.

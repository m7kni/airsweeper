# Optional decoder notices and source map

These are **staged sources, not shipped programs**. No row authorises publication.
The same source pins apply to amd64 and arm64. The links identify the files whose
terms apply. They are not an offer of source. Supply the exact archives, package
patches, build and installation scripts, dated changes and notices alongside each
image. Keep the notices with the programs too. A licence file in an archive does
not by itself cover everything built from it.

[Notice inputs](notice-inputs.json) groups SHA-256 values by program. `local`
files are here. `external` files must come from the named sources below, not
from a similar release. Both groups are required, in addition to the package
notices. A shared file needs only one copy. These hashes identify notice bytes,
not binaries. The list is not a release approval or a runtime program registry.

## Package notices on both architectures

Use the [Ubuntu snapshot](https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/dists/resolute/InRelease)
for `resolute`, `resolute-updates` and `resolute-security`. Check signed indexes,
binary and source versions, patches and hashes for **each** architecture. Keep
`usr/share/doc/<binary-package>/copyright` as `<binary-package>-copyright` for
the named package inputs below. Follow documentation links to their targets.
Provide every referenced `usr/share/common-licenses` text as well. Include the
same material for every library, loader, plugin, Python module and data package
present, even when not a direct dependency. Do not substitute the base image's
notices, infer arm64 coverage from amd64 or rely on a top-level licence search.

The copyright files below matched across the two package builds. The executable
hashes for `atest`, `ffmpeg` and `js8` also matched the respective package members
on both architectures. A package notice for a local build identifies its source
terms, not proof of how it was built. There is no complete verified package
notice set here. In particular, copying a program outside its package directory
can lose the link to its package. Account separately for these inputs:

| Program or library | Source and changes | Terms and notices |
| --- | --- | --- |
| `atest` | `direwolf` 1.8.1+dfsg-2, unmodified package executable | GPL-2.0-or-later. Keep the BSD alternatives, LGPL and NGA notices. Use the GPL option for dual-licensed string routines. |
| `ffmpeg-video` | `ffmpeg` 7:8.0.1-3ubuntu2, renamed executable | Ubuntu GPL build, not the small LGPL audio build. Include the package's component terms and the matching `libav*` and codec packages. Check the actual configuration and enabled libraries before choosing a GPL version. |
| `fldigi-benchmark` | `fldigi` 4.2.10-1, benchmark enabled, flarq disabled. Qualify unqualified `ofstream` as `std::ofstream` in `src/misc/benchmark.cxx`. | GPL-3.0-or-later and public domain parts. Supply the exact edit as well as the distro patch series. An X server is not part of this source. |
| GNU Radio | `gnuradio` series 3.10, release 12.0, package revision 6 for both radio modules | GPL-3.0-or-later with LGPL, BSD, CC0 and other file terms. Keep notices for the installed split packages. |
| Codec 2 | `codec2` 1.2.0-4, `libcodec2-1.2` | LGPL-2.1 with KISS FFT and JMV BSD notices. |
| LAME | `lame` 3.101~svn6525+dfsg-2ubuntu0.1, `libmp3lame0` | LGPL-2.0-or-later overall. The package marks `libmp3lame/fft.c` GPL-1.0-or-later. Check what was linked before treating the whole library as LGPL. |

Both build recipes compile Codec 2 and LAME separately with signed `char` and
floating-point contraction off. Match the actual shared objects, not just their
package names or SONAMEs. Supply those build commands and source packages. Keep
LGPL libraries replaceable or provide the required relinking material. Check
licence compatibility for each linked program, not just the process that starts
it. A copyright grant does not settle patent rights.

## Other source inputs

Unless noted, the recipes show no local source patch beyond packaging. Preserve
upstream headers and notices in the source even when a common licence text is
shared. The full [GPL v2](GPL-2.0), [GPL v3](GPL-3.0), [LGPL v2.1](LGPL-2.1)
and [Apache 2.0](Apache-2.0) texts are here.

| Program | Source, changes and terms |
| --- | --- |
| `dfm09mod`, `m10mod`, `m20mod`, `rs41mod` | [radiosonde_auto_rx 1.9.0](https://github.com/projecthorus/radiosonde_auto_rx/blob/53d03c72ad18ce4357c0cedd1f4acf2bf1efb36e/README.md) specifies GPL v3. These are the four `demod/mod` targets, not the uploader or a grant over telemetry data. |
| `leandvb` | [LeanSDR](https://github.com/pabr/leansdr/blob/e6416aa323fdfa553b7cb1420c3291acaeb7b65a/src/apps/leandvb.cc), GPL-3.0-or-later. Build version string `e6416aa`. |
| `multimon-ng` | [COPYING](https://github.com/EliasOenal/multimon-ng/blob/0722194b7739748e49f18ac1fc76f236d4ca390d/COPYING) contains GPL v2, but the [FLEX](https://github.com/EliasOenal/multimon-ng/blob/0722194b7739748e49f18ac1fc76f236d4ca390d/demod_flex.c) and [FLEX_NEXT](https://github.com/EliasOenal/multimon-ng/blob/0722194b7739748e49f18ac1fc76f236d4ca390d/demod_flex_next.c) files require v3 or later. Use v3 for the combination with v2-or-later code, not v2 alone. Include [cJSON](cJSON-MIT). SDL3 disabled. |
| `tetrapol_dump` | [tetrapol-kit](https://github.com/TenGbps/tetrapol-kit/blob/8378fec8d0e8555c8604714e78f177e2e728db99/README) points to GPL v2. Supply `tetrapol.patch` (SHA-256 `ff2b0a396fde789c4c002cae7666bce53193425fd856d56d91a1c47932361a7b`), changing feature macros in CMake and four test files. |
| `iridium-parser.py` | [iridium-toolkit](https://github.com/muccc/iridium-toolkit/blob/88881243cf5f60f1e9625ab1bee7853a791c4285/README.md#license), [BSD-2-Clause](iridium-toolkit-NOTICE). The recipe copies all top-level Python files. Both `reedsolo.py` and `reedsolo6.py` state public domain. Keep those headers. |
| `gr_satellites` | [gr-satellites](https://github.com/daniestevez/gr-satellites/blob/4210dc45c9725e30d8f612eeec614f3f353cd09c/debian/copyright) uses GPL v3 with component terms. Change the installed script's interpreter to `/usr/bin/python3`. `grsat-copyright` is `debian/copyright`. `grsat-randomizer-MIT` is the first comment of `lib/randomizer.c` through `*/` and one newline. Include [SoftwareMill's MIT notice](SoftwareMill-MIT) from `python/pwsat2_submitter.py`. Keep LGPL v2.1 for `lib/libfec` and `lib/viterbi.*`, Apache 2.0 for `lib/viterbi/`. |
| `jt9`, `wsprd` | [WSJT-X](https://github.com/WSJTX/wsjtx/blob/ccdfaf3c1c109010d15399674ce278167cfde848/debian/copyright.in), GPL-3.0-or-later. Keep the [BSD header notice](fftw3-header-BSD) for `lib/wsprd/fftw3.h` separately from the FFTW library. `wsjtx-NOTICE` is the quoted attribution in [the copyright dialogue](https://github.com/WSJTX/wsjtx/blob/ccdfaf3c1c109010d15399674ce278167cfde848/widgets/mainwindow.cpp), from “The algorithms” to “Development Group.” as one line with a final newline. Display it prominently in derivative works. |
| `js8` | [Debian JS8Call snapshot](https://snapshot.debian.org/archive/debian/20240321T160517Z/pool/main/j/js8call/js8call_2.2.0+ds-5.dsc), binary 2.2.0+ds-5+b1, source 2.2.0+ds-5 including Debian changes. Unmodified `usr/bin/js8`. Keep `js8call-copyright` from that package, including its own prominent WSJT-X and JS8Call attribution for derivative works, GPL v3 library terms and file exceptions. Do not substitute the newer WSJT-X notice. |
| `js8py` | [JS8Py](https://github.com/jketterl/js8py/blob/f7e394b7892d26cbdcce5d43c0b4081a2a6a48f6/debian/copyright), GPL-3.0-or-later. `js8py-copyright` is `debian/copyright`. Keep the JS8Call source and notice too. The installed module set and Python environment still need matching hashes for each architecture. |

The [JS8Py map generator](https://github.com/jketterl/js8py/blob/f7e394b7892d26cbdcce5d43c0b4081a2a6a48f6/build-jsc-map.py)
reads `jsc_map.cpp` from JS8Call. The file in `js8call_2.2.0+ds.orig.tar.xz`
(SHA-256 `9a73458dfe2515eb793f04221ed14bbb3ba83e0c2cd8bbe6cb06ca7dd7b56b18`)
reproduces the pinned `jsc_map.pickle` byte for byte: 262144 entries, pickle
protocol 4, SHA-256 `4dc4fe0d32dd1245453b6f99c4524cc43c1a59ba6a3a191348dda7a9a2d9f6bc`.
This checks the upstream map, not either installed environment.

## Builds to withhold

The following have further rights or provenance gaps. Keep them out even if the
source archives and the package notices above are available.

- `ardopcf`: the [MIT grant](ardop-MIT) excludes external libraries. Credit
  Murphy McCauley and Don Cross for the [FFT](https://github.com/pflarue/ardop/blob/96dec85fc96d7e6d3dd90379fd809ba6cf83b6cc/src/common/FFT.c).
  Its note quotes an attribution request, not a clear grant for the whole port.
  Confirm redistribution of that port and the `lib/ws_server` code. Preserve
  Simon Rockliff's name in the [Reed-Solomon header comment](https://github.com/pflarue/ardop/blob/96dec85fc96d7e6d3dd90379fd809ba6cf83b6cc/lib/rockliff/rrs.c),
  the [HIDAPI original terms](HIDAPI-original), [RawHID notice](RawHID-NOTICE)
  and [zf_log notice](zf_log-MIT) with their respective sources.
- Newer `rtl_433`: the [Mongoose header](https://github.com/merbanan/rtl_433/blob/c7b4bc9a4bd333b304b8cf8f92625f74a63ae9de/include/mongoose.h)
  offers GPL v2 or a commercial licence. The [amalgamation](https://github.com/merbanan/rtl_433/blob/c7b4bc9a4bd333b304b8cf8f92625f74a63ae9de/src/mongoose.c)
  also has Apache 2.0 sections. Establish a compatible grant for the compiled
  combination, not just the application's v2-or-later headers. Retain the
  [microtar notice](microtar-MIT). This is not the Debian `rtl-433` build.
- `iridium-extractor`: [C++ blocks](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/lib/burst_downmix_impl.cc)
  carry GPL-3.0-or-later notices, including “Copyright 2020 Free Software Foundation, Inc.”
  and [“Copyright 2022 gr-iridium author.”](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/lib/fft_channelizer_impl.cc)
  Neither the [script](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/apps/iridium-extractor)
  nor the [flowgraph](https://github.com/muccc/gr-iridium/blob/a09b2546194a644bc756c6f25589ba8869c45433/python/iridium_extractor_flowgraph.py)
  has that notice. No repository-wide grant was found. Confirm coverage before
  distributing them, including the `/usr/bin/python3` interpreter change.
- `satdump`: [SatDump 2 alpha](https://github.com/SatDump/SatDump/blob/9fee0793c7d42bea2d401d330422e18c33c126fa/LICENSE)
  has GPL v3 at the top level. The build forces the version fallback and pins
  `9fee079` in CMake. Match installed plugins and resources to their own grants.
  The [Inmarsat plugin](https://github.com/SatDump/SatDump/blob/9fee0793c7d42bea2d401d330422e18c33c126fa/plugins/inmarsat_support/CMakeLists.txt)
  compiles embedded libacars and mbelib, even if a reader never requests audio.
  The supplied notices cover selected core libraries, mbelib and Apache 2.0
  for DecompWT, not all code. `satdump-bzlib-LICENSE` is `src-core/libs/bzlib/LICENSE`.
  Still account for per-file notices including ASN.1, CharLS, OpenJPEG, fonts,
  maps and bundled data. Check codec rights separately.
- `satframe`: links that same core. The separate arm64 link permits unresolved
  shared-library symbols. Retain both link commands. No grant was established
  for `satframe.cpp` (SHA-256 `aaa26d6c0715b8d5f8b3be3e8a5f200e4025b25a2c27eed0537480b689a4d74c`).
  Linking a GPL library does not itself grant rights to the wrapper.

### Voice programs and libraries

Withhold `dsd-fme`, `dsd-fme-neo` and `dsd-pool`. The [DSD-FME terms](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/COPYRIGHT)
name `dstar_header.c`, `dstar_header.h`, `descramble.h` and `fcs.h` as GPL v2
only. The [D-STAR implementation](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/src/dstar_header.c)
confirms v2 only. The [build](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/CMakeLists.txt)
also takes [fec.c](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/src/fec.c)
(v3) and [rs-12-9.c](https://github.com/lwvmobile/dsd-fme/blob/d2b36f9a6478d3c58ec261278f0fb33e16de9f6f/src/rs-12-9.c)
(v3 or later). The general ISC statement does not resolve these conflicting
file terms. There is no common GPL version for the linked objects.

- The original build links [mbelib](https://github.com/szechyjs/mbelib/blob/9a04ed5c78176a9965f3d43f7aa1b1f5330e771f/COPYRIGHT)
  ([ISC](mbelib-ISC)). The two relinks add MIT-labelled `fme.c` and `neo.c`
  and a symbol-renamed static mbelib-neo archive. Confirm the bridge authorship,
  grant and `build_voice.py` provenance. The ISC [pool wrapper](https://github.com/m7kni/airsweeper/blob/74508e8890cfeb3323dddcc93a8ac44681a3d381/tools/dsd-pool.cpp)
  matches SHA-256 `d7719aaee758841f64f835284b20639cc69e1ec99fe6998f3c1ee5657031a99f`,
  not the current source. The [relink helper](https://github.com/m7kni/airsweeper/blob/d74b09dcbf4fa31c10fe6091288eea8ea83260fc/tools/build_dsd_pool.py)
  is a separate input. Neither wrapper changes the FME conflict.
- Keep `libmbe-neo.so.2` out. The [ETSI notice](https://github.com/arancormonk/mbelib-neo/blob/9366601040556d1ccd65996ba98343bcc7971065/LICENSES/LicenseRef-ETSI-EN-300-395-2-data.txt)
  explicitly withholds any inference of permission for the TETRA tables from
  the project's GPL grant. Absence from a statically linked subset would not
  clear the shared library or permit redistribution of the full source archive.
- `dsd-neo` is not supplied. Its [BCH terms](https://github.com/arancormonk/dsd-neo/blob/56d5405c2af950d1ed4210a639c648fbb45b15b5/LICENSES/LicenseRef-BCH3-Noncommercial.txt)
  require written permission for commercial use, including modifications.
  An unrestricted GPL distribution cannot impose that condition.

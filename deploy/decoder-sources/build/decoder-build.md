# Decoder build inputs

These are the compilation and installation steps for the decoder sources, not a recipe for building the airsweeper image. The image takes existing files. Use the matching source archives, package inventory and checksums for the target architecture. A build instruction here does not grant permission to distribute a program or prove a binary match.

## Prepare the sources

Use a disposable native Linux environment for each architecture. The base was `ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd`. Use Bash from `/` as root, with `nice -n 15`. Start with `ca-certificates` installed without recommended packages. Use only this Deb822 source in APT, with a fresh package index:

```text
Types: deb deb-src
URIs: https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/
Suites: resolute resolute-updates resolute-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
```

Set these APT options for the historical snapshot. Retain signature checks.

```text
APT::Install-Recommends "false";
Acquire::Check-Valid-Until "false";
Acquire::Retries "5";
APT::Update::Error-Mode "any";
```

Place the source inputs in `/inputs`. Use the reduced SatDump archive from the release, not a fresh upstream checkout. Leave the separate Debian Roboto archive packed until the font installation step. Unpack each tar archive in the table below into `/src/NAME` with `tar xzf` and `--strip-components=1`. Do not use a Git working tree: some build systems inspect Git tags. The source archive checksums belong to the release inventory. The prefixes here identify the trees used by the commands.

| NAME | Upstream tree | Revision |
| --- | --- | --- |
| `mbelib` | `szechyjs/mbelib` | `9a04ed5` |
| `fme` | `lwvmobile/dsd-fme` | `d2b36f9` |
| `mbeneo` | `arancormonk/mbelib-neo` | `9366601` |
| `lean` | `pabr/leansdr` | `e6416aa` |
| `multimon` | `EliasOenal/multimon-ng` | `0722194` |
| `rtl433` | `merbanan/rtl_433` | `c7b4bc9a4bd333b304b8cf8f92625f74a63ae9de` |
| `sonde` | `projecthorus/radiosonde_auto_rx` | `53d03c7` |
| `toolkit` | `muccc/iridium-toolkit` | `8888124` |
| `griridium` | `muccc/gr-iridium` | `a09b254` |
| `grsat` | `daniestevez/gr-satellites` | `4210dc4` |
| `satdump` | `SatDump/SatDump` | `9fee079` |
| `wsjtx` | `WSJTX/wsjtx` | `ccdfaf3` |
| `js8py` | `jketterl/js8py` | `f7e394b` |
| `tetrapol` | `TenGbps/tetrapol-kit` | `8378fec` |

For the voice adapters, export these files from this repository into the input directory. This revision matches all five source files byte for byte.

```bash
rev=f5b8e591828e6055c6c1a96b4d7ee48f521da9df
for file in build_dsd_pool.py build_voice.py dsd-pool.cpp fme.c neo.c; do
    git show "$rev:tools/$file" > "/inputs/$file"
done
```

From the input directory, use `sha256sum -c decoder-build.sha256` to check these exports, the adapter, package selections, patches, expected output hashes and this document before use.

## Common compiler environment

Prepare the compiler environment and apply the source changes once. Use a fresh copy of that result for each component section. The output paths below are local to each section. They replace temporary installation paths, not the compiler input paths. The signed character and floating point options matter on arm64.

```bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8
apt-get update
apt-get install -y --allow-downgrades build-essential gfortran cmake git pkg-config \
    ca-certificates curl dpkg-dev python3-dev python3-pybind11 pybind11-dev python3-numpy \
    libsndfile1-dev libpulse-dev libncurses-dev librtlsdr-dev libcodec2-dev libsoapysdr-dev \
    libusb-1.0-0-dev libexpat1-dev libssl-dev libairspy-dev libasound2-dev libx11-dev \
    gnuradio-dev libvolk-dev libspdlog-dev libfftw3-dev liborc-0.4-dev libgmp-dev \
    libboost-all-dev libpng-dev libtiff-dev libjpeg-dev libjemalloc-dev libnng-dev \
    libmbedtls-dev libcurl4-openssl-dev libzstd-dev libsqlite3-dev libhdf5-dev
export CFLAGS='-O2 -fsigned-char -ffp-contract=off' FFLAGS='-O2 -ffp-contract=off'
export CXXFLAGS="$CFLAGS"
arch=$(dpkg --print-architecture)
case $arch in
    amd64) jobs=6; radio_jobs=5; sat_jobs=12 ;;
    arm64) jobs=3; radio_jobs=2; sat_jobs=3 ;;
    *) exit 2 ;;
esac
bins=/out/tools/bin
mkdir -p "$bins"
release() {
    cmake -S "/src/$1" -B "/b/$1" -DCMAKE_BUILD_TYPE=Release "${@:2}"
}
compile() {
    cmake --build "/b/$1" -j"$jobs" "${@:2}"
}
```

## Apply the source changes

Start from fresh source trees in the disposable environment. The [D-STAR patch](fme-dstar-header.patch) replaces the header reader with MIT code derived from this project's `detectors/fourfsk.py`. The four whole-file deletions below are part of the patch. The [TETRAPOL patch](tetrapol.patch) changes the feature macros and cmocka test interface. Neither patch requires timestamps or space prefixes on blank context lines.

The distributed mbelib-neo source omits `src/tetra`. The commands below also handle an upstream tree that still contains that directory. Remove all five CMake references to its four C files before configuration. Do not distribute the removed tables. Check the resulting files against [the patched source hashes](decoder-patched.sha256).

```bash
(
    cd /src
    if test -d mbeneo/src/tetra; then
        rm -r mbeneo/src/tetra
    fi
    sed -i '/src\/tetra\/tetra_acelp/d' mbeneo/CMakeLists.txt
    rm fme/include/{descramble.h,dstar_header.h,fcs.h} fme/src/dstar_header.c
    patch --batch --fuzz=0 -d fme -p1 < /inputs/fme-dstar-header.patch
    patch --batch --fuzz=0 -d tetrapol -p1 < /inputs/tetrapol.patch
    sha256sum -c /inputs/decoder-patched.sha256
)
```

## Voice

Use the `voice-parts` steps below on both architectures. All three programs use the patched FME objects. The exported Python scripts contain the symbol renaming, wrapper list and link commands. The two adapted programs use only the static archive from mbelib-neo. The runtime also needs the original mbelib shared library from the same source and install prefix.

The static archive embeds pffft-neo. Keep the release input `pffft-neo.tgz` packed. Copy it under the name that `mbeneo/cmake/Pffft.cmake` checks against `mbeneo/tools/ci-dependency-pins.env`. CMake then verifies and extracts the local archive instead of downloading it.

```bash
pffft=e8596da7ce2b28b325b3224bf95bcf88427aefbb
echo 'db95437f1deb7022cc5c551a35743e94635c6bf9e1124c6ab710a7ba727a7c09  /inputs/pffft-neo.tgz' | sha256sum -c -
install -Dm644 /inputs/pffft-neo.tgz \
    "/src/mbeneo/third_party/pffft-neo-$pffft.tar.gz"
jobs=3
mkdir -p /src/tools /out/voice
cp /inputs/{build_dsd_pool.py,build_voice.py,dsd-pool.cpp,fme.c,neo.c} /src/tools/
release mbelib -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_POLICY_VERSION_MINIMUM=3.5
compile mbelib
cmake --install /b/mbelib
ldconfig
release mbeneo -DMBELIB_BUILD_TESTS=OFF -DMBELIB_BUILD_EXAMPLES=OFF \
    -DFETCHCONTENT_FULLY_DISCONNECTED=ON
compile mbeneo --target mbe-static
install -D "$(find /b/mbeneo -name libmbe-neo.a)" /opt/dv/lib/libmbe-neo.a
mkdir -p /opt/dv/include
cp -R /src/mbeneo/include/mbelib-neo /opt/dv/include/
find /b/mbeneo -name '*.h' -path '*mbelib-neo*' -exec cp {} /opt/dv/include/mbelib-neo/ \;
release fme -DCMAKE_POLICY_VERSION_MINIMUM=3.5
compile fme
install /b/fme/dsd-fme /out/voice/
python3 /src/tools/build_voice.py /b/fme /opt/dv /out/v
mv /out/v/{dsd-fme-neo,dsd-pool} /out/voice/
for program in /out/voice/*; do
    symbols=$(nm -C "$program")
    if grep -iE 'dstar_header_decode|FECdecoder|calc_fcs|ccittTab|tetra_acelp|mbe_tetra' <<< "$symbols"; then
        exit 1
    fi
done
```

Take these three files for `voice/` in place of any earlier voice outputs, including those in `arm64-parts`. The separate runtime library step stages mbelib with `DESTDIR=/out cmake --install /b/mbelib`. Do not install the mbelib-neo shared library.

## Sound libraries

The compilation steps replace the packaged libraries on both architectures. Start from the unpacked Ubuntu source packages, including their distribution patches, not the upstream releases.

```bash
mkdir -p /src/c2 /src/lame
cd /src/c2
apt-get source codec2=1.2.0-4
cmake -S codec2-1.2.0 -B /b/c2 -DCMAKE_BUILD_TYPE=Release -DUNITTEST=OFF \
    -DCMAKE_POLICY_VERSION_MINIMUM=3.5
compile c2 --target codec2
cd /src/lame
apt-get install -y nasm
apt-get source 'lame=3.101~svn6525+dfsg-2ubuntu0.1'
cd lame-3*
./configure --disable-static --disable-frontend --enable-nasm
make -j"$jobs"
lib=/out/usr/lib/$(dpkg-architecture -qDEB_HOST_MULTIARCH)
mkdir -p "$lib"
cp -L /b/c2/src/libcodec2.so.1.2 libmp3lame/.libs/libmp3lame.so.0 "$lib/"
```

## rtl_433

Both architectures use `rtl433-parts` rather than the distribution's executable. File input needs no TLS. Disable OpenSSL explicitly even though the common environment contains its headers. Check that neither OpenSSL library appears in the dependencies before placing the file under the decoder root.

```bash
jobs=3
release rtl433 -DBUILD_DOCUMENTATION=OFF -DENABLE_OPENSSL=OFF
compile rtl433
install -D /b/rtl433/src/rtl_433 /out/rtl_433
libraries=$(ldd /out/rtl_433)
printf '%s\n' "$libraries"
if grep -E 'ssl|crypto' <<< "$libraries"; then
    exit 1
fi
install -Dm755 /out/rtl_433 /out/usr/local/bin/rtl_433
```

## Standalone programs and Python toolkit

```bash
cd /src/lean/src/apps
make -j1 leandvb VERSION=e6416aa CXXFLAGS='-O3 -I.. -fsigned-char -ffp-contract=off -DVERSION=\"e6416aa\"'
install leandvb "$bins/"
cd /
release multimon -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_DISABLE_FIND_PACKAGE_SDL3=ON
compile multimon
install -D /b/multimon/multimon-ng /out/usr/bin/multimon-ng
make -C /src/sonde/demod/mod -j"$jobs" CFLAGS="$CFLAGS" rs41mod dfm09mod m10mod m20mod
install -Dt /out/usr/share/radiosonde_auto_rx /src/sonde/demod/mod/{rs41mod,dfm09mod,m10mod,m20mod}
install -Dt /out/usr/src/iridium-toolkit /src/toolkit/*.py
```

## GNU Radio extensions

Use the Ubuntu GNU Radio package. The only edits to the two installed entry points select the system Python interpreter.

```bash
for name in griridium grsat; do
    release "$name" -DCMAKE_INSTALL_PREFIX=/usr -DENABLE_DOXYGEN=OFF -DENABLE_MANPAGES=OFF \
        -DGR_PYTHON_DIR=/usr/lib/python3/dist-packages -DPYTHON_EXECUTABLE=/usr/bin/python3
    cmake --build "/b/$name" -j"$radio_jobs"
    DESTDIR=/out cmake --install "/b/$name"
done
sed -i '1s|.*|#!/usr/bin/python3|' /out/usr/bin/{gr_satellites,iridium-extractor}
```

Keep `usr/bin` and `usr/lib`, not `usr/include` or `usr/share` from this section.

## SatDump and satframe

The edit below supplies the version without a Git checkout. `CI=1` prevents native CPU tuning. The list of disabled plugins comes from the pinned source, not the local hardware.

```bash
sed -i 's/if(GIT_HAS_TAG STREQUAL "undefined"/if(TRUE OR GIT_HAS_TAG STREQUAL "undefined"/; s/[$]{GIT_HASH}/9fee079/g' /src/satdump/CMakeLists.txt
mapfile -t off < <(grep -ohE 'PLUGIN_[A-Z0-9_]*(SDR_SUPPORT|SPYSERVER_SUPPORT|RTLTCP_SUPPORT|SERVER_SUPPORT|_SINK|_APP)' \
    /src/satdump/plugins/CMakeLists.txt | sort -u | sed 's/.*/-D&=OFF/')
CI=1 release satdump -DCMAKE_INSTALL_PREFIX=/usr -DBUILD_GUI=OFF -DBUILD_OPENCL=OFF \
    -DENABLE_CRASHDUMP=OFF "${off[@]}"
CI=1 cmake --build /b/satdump -j"$sat_jobs"
DESTDIR=/out cmake --install /b/satdump
```

Omit headers, icons and desktop entries. The reduced SatDump sources omit the GUI themes, icon and all upstream fonts. Offline rendering needs `fonts/font.ttf`. Both architectures use plain Roboto Medium from Debian `fonts-roboto-unhinted` version `2:0~20170802-4` (Apache-2.0). The font change needs no decoder rebuild.

To reproduce that file alone, use the separate [Debian source archive](https://deb.debian.org/debian/pool/main/f/fonts-roboto/fonts-roboto_0~20170802.orig.tar.xz). Take the unhinted output, not the hinted file of the same name. Set `inputs` to the archive directory and `dest` to a fresh staging root if you are not using `/inputs` and `/out`.

```bash
(
    set -euo pipefail
    archive=${inputs:-/inputs}/fonts-roboto_0~20170802.orig.tar.xz
    font=${dest:-/out}/usr/share/satdump/resources/fonts/font.ttf
    printf '28729751815fa424282f9e534ac21ce11313969b67bb4ab278268fdcb23967e1  %s\n' "$archive" | sha256sum -c -
    mkdir -p "${font%/*}"
    tar -xJOf "$archive" fonts-roboto-0~20170802/out/RobotoTTF/Roboto-Medium.ttf > "$font"
    printf '7984aafeaf437899ce89b251d2875fc5048cb7d290152eac070239cca7ff726c  %s\n' "$font" | sha256sum -c -
)
```

Keep the Roboto copyright notice and the full Apache 2.0 licence with the distribution. The source archive contains the licence in `fonts-roboto-0~20170802/LICENSE`.

On amd64 use that build to link [satframe.cpp](satframe.cpp):

```bash
cmake --install /b/satdump
ldconfig
cp /inputs/satframe.cpp /src/
mkdir -p /aero/usr/local/bin
g++ -O2 -std=c++17 -fsigned-char -ffp-contract=off -DSOURCE_PATH_SIZE=0 \
    -I/src/satdump/src-core -I/src/satdump/src-core/libs /src/satframe.cpp \
    -o /aero/usr/local/bin/satframe -lsatdump_core
```

For `arm64-parts` start again from the common compiler environment with fresh SatDump sources. The separate link used the arm64 `libsatdump_core.so` from the existing SatDump installation, not a second full build. Place that library in `/src`.

The reported arm64 environment used `g++-15` `15.2.0-16ubuntu1`, `libc6-dev` `2.43-2ubuntu2.9`, `libvolk-dev` `3.3.0-2` and `libsqlite3-dev` `3.46.1-9ubuntu0.5`. The supplied arm64 `satframe` and `tetrapol_dump` came from earlier compilations of these sources. Fresh builds produced different hashes. Use the release inventory to verify the supplied files, not the hashes of a rebuild.

```bash
cp /inputs/satframe.cpp /src/
mkdir -p /out/usr/local/bin
g++ -O2 -std=c++17 -fsigned-char -ffp-contract=off -DSOURCE_PATH_SIZE=0 \
    -I/src/satdump/src-core -I/src/satdump/src-core/libs /src/satframe.cpp \
    -o /out/usr/local/bin/satframe -L/src -l:libsatdump_core.so \
    -Wl,--allow-shlib-undefined -Wl,--unresolved-symbols=ignore-in-shared-libs
g++ --version | head -1
dpkg-query -W g++-15 libc6-dev libvolk-dev libsqlite3-dev
```

## Amateur tools

The `sed` command is the complete local fldigi patch. Apply it after the Ubuntu package patches. The benchmark helper is the resulting `fldigi` executable under a different name.

```bash
apt-get install -y libhamlib-dev qtbase5-dev qttools5-dev qttools5-dev-tools qtmultimedia5-dev \
    libqt5serialport5-dev libqt5websockets5-dev libfltk1.3-dev libsamplerate0-dev \
    portaudio19-dev libudev-dev libgpiod-dev libxft-dev gettext autoconf automake libfontconfig-dev
release wsjtx -DWSJT_GENERATE_DOCS=OFF -DWSJT_SKIP_MANPAGES=ON -DWSJT_BUILD_UTILS=OFF \
    -DWSJT_BUILD_TESTS=OFF -DWSJT_SKIP_MAP65=ON
compile wsjtx --target jt9 wsprd
install /b/wsjtx/{jt9,wsprd} "$bins/"
mkdir -p /src/fldigi
cd /src/fldigi
apt-get source fldigi=4.2.10-1
cd fldigi-4.2.10*
sed -i -E 's/(^|[^:[:alnum:]_])ofstream /\1std::ofstream /g' src/misc/benchmark.cxx
flags='-O0 -g0 -fsigned-char -ffp-contract=off'
./configure --enable-benchmark --disable-flarq CXXFLAGS="$flags" CFLAGS="$flags"
make -C src -j"$jobs"
install src/fldigi "$bins/fldigi-benchmark"
```

JS8 came from the Debian binary package `js8call_2.2.0+ds-5+b1` for the target architecture. Extract it with `dpkg-deb -x` and install `usr/bin/js8` in `tools/bin`. JS8Py is a separate source tree. No local compilation or regeneration of its map took place.

## TETRAPOL

Both the amd64 build and `arm64-parts` use the patched sources and six build jobs. Use the common C and C++ flags `-O2 -fsigned-char -ffp-contract=off` and the [arm64 environment above](#satdump-and-satframe) for the arm64 build.

```bash
apt-get install -y libglib2.0-dev libcmocka-dev libjson-c-dev
jobs=6
release tetrapol -DCMAKE_POLICY_VERSION_MINIMUM=3.5
compile tetrapol
ctest --test-dir /b/tetrapol
install -D "$(find /b/tetrapol -name tetrapol_dump -type f)" /out/usr/local/bin/tetrapol_dump
```

## Packaged programs and JS8Py

Use the base with the same APT settings, before installing build dependencies. [Package selections](decoder-packages.list) are installation inputs, not a list of files distributed. Use the package inventory for the actual runtime versions. Each row gives the package name followed by the dot-separated version components as fields. The commands below show the decoder subset. The arm64 environment also installed `curl` and `ca-certificates`. `atest` comes from Dire Wolf. The installed `ffmpeg` is the program behind `ffmpeg-video`.

```bash
awk '{sub(/ /,"="); gsub(/ /,"."); print}' /inputs/decoder-packages.list | xargs apt-get install -y --allow-downgrades
apt-get install -y direwolf ffmpeg libairspy0 gnuradio python3-venv
top=/opt/airsweeper-tools/amateur-v2
install -Dt "$top/bin" /usr/bin/atest /usr/bin/ffmpeg
/usr/bin/python3.14 -I -m venv --without-pip --system-site-packages --copies "$top/js8env"
install -Dm644 -t "$top/js8env/lib/python3.14/site-packages/js8py" /src/js8py/js8py/{*.py,jsc_map.pickle}
```

The contents of that prefix become `tools` under the decoder root. Keep the Python package directory separate from the image's own interpreter. The runtime uses the bundled loader and libraries. These instructions cover component builds, not image assembly or an assurance of byte-identical output.

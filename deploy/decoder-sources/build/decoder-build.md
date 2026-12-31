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

Place the source inputs in `/inputs`. Unpack each upstream tar archive below into `/src/NAME` with `tar xzf` and `--strip-components=1`. Do not use a Git working tree: some build systems inspect Git tags. The source archive checksums belong to the release inventory. The prefixes here identify the trees used by the commands.

| NAME | Upstream tree | Revision |
| --- | --- | --- |
| `mbelib` | `szechyjs/mbelib` | `9a04ed5` |
| `fme` | `lwvmobile/dsd-fme` | `d2b36f9` |
| `mbeneo` | `arancormonk/mbelib-neo` | `9366601` |
| `ardop` | `pflarue/ardop` | `96dec85` |
| `lean` | `pabr/leansdr` | `e6416aa` |
| `multimon` | `EliasOenal/multimon-ng` | `0722194` |
| `rtl433` | `merbanan/rtl_433` | `c7b4bc9` |
| `sonde` | `projecthorus/radiosonde_auto_rx` | `53d03c7` |
| `toolkit` | `muccc/iridium-toolkit` | `8888124` |
| `griridium` | `muccc/gr-iridium` | `a09b254` |
| `grsat` | `daniestevez/gr-satellites` | `4210dc4` |
| `satdump` | `SatDump/SatDump` | `9fee079` |
| `wsjtx` | `WSJTX/wsjtx` | `ccdfaf3` |
| `js8py` | `jketterl/js8py` | `f7e394b` |
| `tetrapol` | `TenGbps/tetrapol-kit` | `8378fec` |

For the voice adapters, export these files from this repository into the input directory. This revision matches all five source files byte for byte. Later versions of `dsd-pool.cpp` differ.

```bash
rev=279840c989677ba72aa119542046649f482dc6b3
for file in build_dsd_pool.py build_voice.py dsd-pool.cpp fme.c neo.c; do
    git show "$rev:tools/$file" > "/inputs/$file"
done
```

From the input directory, use `sha256sum -c decoder-build.sha256` to check these exports, the adapter, package selections, patch and this document before use.

## Common compiler environment

Use a fresh copy of this environment for each following section. The output paths below are local to each section. They replace temporary installation paths, not the compiler input paths. The signed character and floating point options matter on arm64.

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

## Voice

The two adapted programs use the original FME objects. The exported Python scripts contain the exact symbol renaming, wrapper list and link commands. Only the static archive from mbelib-neo feeds those commands. Do not include its shared library or the separate dsd-neo program.

```bash
mkdir -p /src/tools /out/voice
cp /inputs/{build_dsd_pool.py,build_voice.py,dsd-pool.cpp,fme.c,neo.c} /src/tools/
release mbelib -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_POLICY_VERSION_MINIMUM=3.5
compile mbelib
cmake --install /b/mbelib
DESTDIR=/out cmake --install /b/mbelib
ldconfig
release fme -DCMAKE_POLICY_VERSION_MINIMUM=3.5
compile fme
install /b/fme/dsd-fme /out/voice/
release mbeneo -DCMAKE_INSTALL_PREFIX=/opt/dv -DCMAKE_INSTALL_LIBDIR=lib \
    -DMBELIB_BUILD_TESTS=OFF -DMBELIB_BUILD_EXAMPLES=OFF
compile mbeneo
cmake --install /b/mbeneo
python3 /src/tools/build_voice.py /b/fme /opt/dv /out/adapted
install /out/adapted/{dsd-fme-neo,dsd-pool} /out/voice/
```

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

## Standalone programs and Python toolkit

```bash
make -C /src/ardop -j"$jobs" CFLAGS="-std=gnu17 -fpermissive -g -MMD $CFLAGS" ardopcf
install /src/ardop/ardopcf "$bins/"
cd /src/lean/src/apps
make -j1 leandvb VERSION=e6416aa CXXFLAGS='-O3 -I.. -fsigned-char -ffp-contract=off -DVERSION=\"e6416aa\"'
install leandvb "$bins/"
cd /
release multimon -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_DISABLE_FIND_PACKAGE_SDL3=ON
compile multimon
install -D /b/multimon/multimon-ng /out/usr/bin/multimon-ng
release rtl433 -DBUILD_DOCUMENTATION=OFF
compile rtl433
install -D /b/rtl433/src/rtl_433 /out/usr/local/bin/rtl_433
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

Omit headers, icons and desktop entries. On amd64 use that build to link [satframe.cpp](satframe.cpp):

```bash
cmake --install /b/satdump
ldconfig
cp /inputs/satframe.cpp /src/
mkdir -p /aero/usr/local/bin
g++ -O2 -std=c++17 -fsigned-char -ffp-contract=off -DSOURCE_PATH_SIZE=0 \
    -I/src/satdump/src-core -I/src/satdump/src-core/libs /src/satframe.cpp \
    -o /aero/usr/local/bin/satframe -lsatdump_core
```

The separate arm64 link used the same adapter, the SatDump tree at `/s/src` and its arm64 `libsatdump_core.so` in `/l`. The link command does not identify the compiler package or the rest of that environment.

```bash
cp /inputs/satframe.cpp /s/
g++ -O2 -DSOURCE_PATH_SIZE=0 -std=c++17 -fsigned-char -ffp-contract=off \
    -I/s/src/src-core -I/s/src/src-core/libs /s/satframe.cpp -o /s/satframe.arm64 \
    -L/l -Wl,--allow-shlib-undefined -Wl,--unresolved-symbols=ignore-in-shared-libs \
    -l:libsatdump_core.so
readelf -d /s/satframe.arm64 | grep NEEDED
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

The [patch](tetrapol.patch) changes the feature macros and the cmocka test interface. Blank context lines have no space prefix. Check the patched blob IDs against the `index` lines with `git hash-object` before building. The amd64 steps are below. The arm64 inventory names the same source and patch, but its separate compiler invocation is not established by these steps.

```bash
apt-get install -y libglib2.0-dev libcmocka-dev libjson-c-dev
patch -d /src/tetrapol -p1 < /inputs/tetrapol.patch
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

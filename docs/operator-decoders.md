---
kind: guide
reader: operator
---

# Build optional decoders for local use

You can supply Redsea, ft8_lib or the FreeDV RADE modem to a local installation of
`airsweeper listen`. None ships in the image. Installing a program on the host does
not make it visible inside a container or add a mode to an older reader.

## Prepare a private build directory

Use a new directory outside the airsweeper checkout on Linux. Choose a path
without spaces for the compiler flags. Run the setup below
in a fresh shell, then run only the sections you need in that shell. You need Git
and a C toolchain. The commands fetch source from GitHub. They pin the upstream
projects, not your system packages. Check the licences of your installed libraries
before building. These recipes are for local use, not redistribution.

```sh
set -eu
umask 077
prefix="$PWD/local"
mkdir -p "$prefix/bin"
export PATH="$prefix/bin:$PATH"
source_at() {
    git init -q "$1"
    git -C "$1" remote add origin "https://github.com/$2.git"
    git -C "$1" fetch -q --depth=1 --no-tags --filter=blob:none origin "$3"
    test "$(git -C "$1" rev-parse FETCH_HEAD)" = "$3"
    dir=$1
    shift 3
    git -C "$dir" checkout -q FETCH_HEAD -- "$@"
}
```

## Redsea for RDS2

Use `rds2` at the centre of a broadcast FM channel. Redsea receives the FM
multiplex, which includes programme components, not a stereo audio file.
The reader keeps group metadata, not programme audio, text or transferred files.
Leave this mode off if local processing of the multiplex is not allowed.

You need C++, CMake, Meson, Ninja, pkg-config, system iconv, libsndfile development
files and nlohmann JSON headers (at least 3.9.0). On Debian the last two packages
are `libsndfile1-dev` and `nlohmann-json3-dev`. Use a clean environment without a
second installation of liquid-dsp. The local library path goes into the executable
because the reader does not pass `LD_LIBRARY_PATH` to the decoder.

```sh
source_at dsp jgaeddert/liquid-dsp edae350e2973d706620608c7aeee7a91ca792219 \
    LICENSE CMakeLists.txt cmake include src
source_at rds windytan/redsea 4cc27df9939798e800c4ff7cb484be6d9bf68b4d \
    LICENSE meson.build meson_options.txt ext src
cmake -S dsp -B dsp/build -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX="$prefix" -DCMAKE_INSTALL_LIBDIR=lib \
    -DFIND_FFTW=OFF -DENABLE_SIMD=OFF -DBUILD_EXAMPLES=OFF \
    -DBUILD_AUTOTESTS=OFF -DBUILD_BENCHMARKS=OFF
cmake --build dsp/build
cmake --install dsp/build
PKG_CONFIG_PATH="$prefix/lib/pkgconfig" CPLUS_INCLUDE_PATH="$prefix/include" \
    LIBRARY_PATH="$prefix/lib" LDFLAGS="-L$prefix/lib -Wl,-rpath,$prefix/lib" \
    meson setup rds/build rds --wrap-mode=nodownload --buildtype=release
CPLUS_INCLUDE_PATH="$prefix/include" meson compile -C rds/build
install rds/build/redsea "$prefix/bin/"
command -v redsea
ldd "$prefix/bin/redsea"
```

Check that `libliquid` resolves under `local/lib` and nothing says `not found`.
Keep that directory in place. Disabling FFTW does not remove the audio codec in
[liquid-dsp](https://github.com/jgaeddert/liquid-dsp/blob/edae350e2973d706620608c7aeee7a91ca792219/src/audio/src/cvsd.c).
[libsndfile can also include speech coding](https://github.com/libsndfile/libsndfile/blob/72f6af15e8f85157bd622ed45b979025828b7001/src/GSM610/README).

Read the MIT licences for [Redsea](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/LICENSE)
and [liquid-dsp](https://github.com/jgaeddert/liquid-dsp/blob/edae350e2973d706620608c7aeee7a91ca792219/LICENSE),
both forms of the ISC notice in [Redsea's main program](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/src/redsea.cc)
and [input header](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/src/io/input.hh),
and the [BSD-3-Clause iconvpp notice](https://github.com/windytan/redsea/blob/4cc27df9939798e800c4ff7cb484be6d9bf68b4d/ext/iconvpp/iconv.hpp).

## ft8_lib for FT8 and FT4

Choose `ft8-lib` or `ft4-lib` to use `decode_ft8` even if WSJT-X is installed.
The decoder reports a sync score, not a calibrated signal level. The ordinary
`ft8` and `ft4` modes still use `jt9`.

```sh
source_at ft kgoba/ft8_lib 50ee0c06361388a992c80a1af9c1189652b72e51 \
    LICENSE Makefile common demo/decode_ft8.c fft ft8
gcc -std=gnu11 -O2 -Ift ft/demo/decode_ft8.c ft/common/*.c ft/fft/*.c ft/ft8/*.c \
    -lm -o "$prefix/bin/decode_ft8"
command -v decode_ft8
```

See the [MIT licence](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/LICENSE)
and the BSD-3-Clause notices for the [complex](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/fft/kiss_fft.c)
and [real](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/fft/kiss_fftr.c)
KISS FFT routines. The [CRC source](https://github.com/kgoba/ft8_lib/blob/50ee0c06361388a992c80a1af9c1189652b72e51/ft8/crc.c)
credits an adaptation. Permission to redistribute that adaptation has not been established here.

## FreeDV RADE V2

Use `freedv-rade` with the upper sideband dial frequency. The reader counts valid
modem outputs per window. This is a measurement, not a checked message. It discards
the feature stream and does not synthesise speech.

Check the [build prerequisites](https://github.com/freedv/rade_c/blob/e60b1b3dea671853856b3c95f2b965c293f888a2/README.md)
first. The source includes trained weights and the build fetches Opus. Even the
receive target uses a [library linked with neural vocoders](https://github.com/freedv/rade_c/blob/e60b1b3dea671853856b3c95f2b965c293f888a2/src/CMakeLists.txt).
The [upstream licence notes](https://github.com/freedv/rade_c/blob/e60b1b3dea671853856b3c95f2b965c293f888a2/README.md#licence)
specify BSD-2-Clause for rade_c and BSD-3-Clause for Opus. Keep the build tree in
place so the executable can find its shared library.

```sh
source_at rade freedv/rade_c e60b1b3dea671853856b3c95f2b965c293f888a2 .
cmake -S rade -B rade/build -DCMAKE_BUILD_TYPE=Release
cmake --build rade/build --target rade_rx_iq
export PATH="$PWD/rade/build/src:$PATH"
command -v rade_rx_iq
ldd "$PWD/rade/build/src/rade_rx_iq"
```

## Check the reader environment

Start [the listen command](listen.md) from the same shell. Use absolute paths:
the decoders run in temporary directories. If you use a service, check `PATH` as
the service user. A missing program or a non-zero exit is a reader error, not
silence. The command checks above show which tools are visible, not whether they
decode a signal.

- For `rds2`, check for `redsea` and its shared libraries.
- For `ft8-lib` or `ft4-lib`, check for `decode_ft8`. Neither mode falls back to WSJT-X.
- For `freedv-rade`, a missing `rade_rx_iq` means you need the absolute
  `rade/build/src` directory on `PATH`, not the parent build directory.

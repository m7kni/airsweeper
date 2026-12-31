# Never pass a private reference here: build args, logs and cache layers can be public.
# Matching source and patches: https://github.com/m7kni/airsweeper/releases/tag/decoder-sources-20261231-7
ARG DECODER_IMAGE=ghcr.io/m7kni/airsweeper-decoder-inputs@sha256:afeacfe3e3959fdc56442bbed45ee92650915dc00d4340d58626da1ee5a74528
FROM scratch AS empty-decoders
WORKDIR /opt/decoders

# A local test input. BuildKit skips this stage for normal builds.
FROM empty-decoders AS fixture-amd64
COPY tools/decoder-fixture/sample ./root/usr/lib/x86_64-linux-gnu/satdump/sample

FROM empty-decoders AS fixture-arm64
COPY tools/decoder-fixture/sample ./root/usr/lib/aarch64-linux-gnu/satdump/sample

FROM fixture-${TARGETARCH} AS invented-decoders
COPY --chmod=755 tools/decoder-fixture/run ./run
COPY --chmod=755 tools/decoder-fixture/probe ./bin/probe
COPY --chmod=755 tools/decoder-fixture/payload ./root/usr/bin/probe
COPY tools/decoder-fixture/sample ./root/usr/share/satdump/sample
COPY tools/decoder-fixture/sample ./root/usr/lib/libpython3.15.so.1.0
COPY tools/decoder-fixture/sample ./root/usr/bin/python
COPY tools/decoder-fixture/sample ./root/usr/bin/ffmpeg

# A second local fixture for the release-only package selection.
FROM invented-decoders AS invented-release
WORKDIR /opt/decoders
COPY --chmod=755 tools/decoder-fixture/probe ./bin/rtl_433
COPY --chmod=755 tools/decoder-fixture/probe ./bin/ffmpeg-video
COPY tools/decoder-fixture/python/iridium-parser.py ./root/usr/src/iridium-toolkit/iridium-parser.py
COPY tools/decoder-fixture/python/js8py/ ./root/tools/js8env/lib/python3.14/site-packages/js8py/
COPY tools/decoder-fixture/sample ./root/tools/js8env/lib/python3.14/site-packages/unrelated_fixture.py
COPY tools/decoder-fixture/python/js8py/__init__.py ./root/usr/lib/python3/dist-packages/crcmod/
COPY tools/decoder-fixture/python/js8py/__init__.py ./root/usr/lib/python3/dist-packages/pkg_resources/
COPY tools/decoder-fixture/python/js8py/__init__.py ./root/usr/lib/python3/dist-packages/packaging/
COPY tools/decoder-fixture/python/js8py/__init__.py ./root/usr/lib/python3/dist-packages/jaraco/
COPY tools/decoder-fixture/python/js8py/__init__.py ./root/usr/lib/python3/dist-packages/more_itertools/
COPY tools/decoder-fixture/python/js8py/__init__.py ./root/usr/lib/python3/dist-packages/setuptools/_vendor/platformdirs/

# renovate: datasource=docker depName=python versioning=docker
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS python-tools
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./

# Export only the locked test runner. Never ship development tools in the runtime image.
FROM python-tools AS pytest-build
RUN uv export --locked --offline --only-dev --no-emit-project --no-annotate > /tmp/dev && \
    awk '/^[^ ]/ {keep = /^(pytest|iniconfig|packaging|pluggy|pygments)==/} keep' /tmp/dev > /tmp/pytest && \
    uv pip install --require-hashes --only-binary :all: --target /test-tools -r /tmp/pytest && \
    PYTHONPATH=/test-tools python -m pytest --version

FROM scratch AS image-test-tools
COPY --from=pytest-build /test-tools/ /

FROM python-tools AS build
COPY src/ ./src/
RUN UV_PROJECT_ENVIRONMENT=/opt/airsweeper UV_PYTHON=/usr/local/bin/python UV_PYTHON_DOWNLOADS=never \
    uv sync --locked --no-dev --extra otel --extra search --no-editable --no-cache --compile-bytecode

# Fetch only the selected files from the pinned source trees.
FROM python-tools AS sources
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git
WORKDIR /sources
RUN <<'EOF'
set -eu
source_tree() {
    name=$1 repo=$2 commit=$3 tree=$4
    shift 4
    git init -q "$name"
    git -C "$name" remote add origin "https://github.com/$repo.git"
    git -C "$name" fetch -q --no-tags --depth=1 --filter=blob:none origin "$commit"
    test "$(git -C "$name" rev-parse FETCH_HEAD^{tree})" = "$tree"
    git -C "$name" checkout -q FETCH_HEAD -- "$@"
    printf '%s %s %s %s\n' "$name" "$repo" "$commit" "$tree" >> provenance
}
source_tree mc SarahRoseLives/MeshCoreSniffer 99a0590a6de8873d2622534996ecef2fd25b5b31 034ba716a167f7525aff4992903078511bad91bb LICENSE NOTICE.md src/lora.cpp src/lora.h src/fft.h
source_tree ac szpajder/libacars 88402846bd0521627503e13c7c69e513f37979a0 1ab1399862d760f468ef8700356a97c821db5f37 LICENSE.md README.md CMakeLists.txt cmake_uninstall.cmake.in examples libacars
source_tree hack pothosware/SoapyHackRF 0b8d3f691ed53eae8e9837804a5dcecd313bd15a 52e386a59c3e469e5787faca2e27261e95abdb52 LICENSE SoapyHackRF.hpp HackRF_Registration.cpp HackRF_Settings.cpp HackRF_Session.cpp HackRF_Streaming.cpp
source_tree play pothosware/SoapySDRPlay3 845b4da8a7c6fb2e7864391ef0210033f41410ed ee1f3e751309df75fc37bdbabe92f95d27b38c59 LICENSE.txt SoapySDRPlay.hpp Registration.cpp Settings.cpp Streaming.cpp sdrplay_api.cpp
EOF

FROM sources AS radios
RUN apt-get update && apt-get install -y --no-install-recommends libhackrf-dev libsoapysdr-dev
COPY tools/radio /radio
# Ship the original inputs, licences and changes together. No vendor API kit.
RUN --network=none <<'EOF'
set -eu
doc=/radio-out/usr/share/doc/airsweeper/radio
mkdir -p "$doc"
grep -E '^(hack|play) ' provenance > "$doc/provenance"
tar --exclude=.git -czf "$doc/sources.tar.gz" hack play -C / radio
sh /radio/build
EOF

FROM sources AS decoders
COPY tools/meshcore-phy.cpp ./
RUN --network=none <<'EOF'
set -eu
mkdir -p /out/bin /out/lib /notices
g++ -std=c++17 -O2 -Imc/src meshcore-phy.cpp -o /out/bin/meshcore-phy
cmake -S ac -B ac/build -DCMAKE_BUILD_TYPE=Release -DZLIB=OFF -DLIBXML2=OFF -DJANSSON=OFF -DCMAKE_SKIP_RPATH=ON
cmake --build ac/build --target decode_acars_apps -j 4
install ac/build/examples/decode_acars_apps /out/bin/
cp -a ac/build/libacars/libacars-2.so* /out/lib/
strip /out/bin/* /out/lib/libacars-2.so
cp --parents mc/LICENSE mc/NOTICE.md ac/LICENSE.md /notices/
grep -A90 '^## Licenses' ac/README.md > /notices/ac/notices
EOF

# A small FFmpeg for sound files. Debian's brings about 200 packages, most of them for video.
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS ffmpeg
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libc6-dev libmp3lame-dev make nasm xz-utils
# Renovate offers new releases (see renovate.json), but the checksum needs a hand: check the release's .asc signature with
# the key on https://ffmpeg.org/download.html, then put its checksum here. "just image-sources" reads this line too.
ADD --checksum=sha256:1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433 https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz /ffmpeg.tar.xz
WORKDIR /ffmpeg
# LGPL only, and no network. The adts and aac parts are for "listen --format aac".
RUN tar -xJf /ffmpeg.tar.xz --strip-components=1 && \
    ./configure --toolchain=hardened --disable-everything --disable-autodetect --disable-network \
        --disable-debug --disable-doc --disable-avdevice --disable-swscale --disable-ffplay --disable-ffprobe \
        --enable-libmp3lame --enable-protocol=file,pipe \
        --enable-demuxer=mp3,wav,flac,pcm_s16le --enable-muxer=mp3,wav,flac,pcm_s16le,adts \
        --enable-decoder=mp3float,flac,pcm_u8,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le \
        --enable-encoder=libmp3lame,flac,pcm_s16le,aac \
        --enable-filter=aresample,asetpts,atrim,concat,loudnorm,volume && \
    make -j"$(nproc)" ffmpeg

FROM ${DECODER_IMAGE} AS decoder-input

FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
LABEL org.opencontainers.image.source=https://github.com/m7kni/airsweeper \
      org.opencontainers.image.description="Sweeps radio spectrum and works out what every signal is"
# Debian radio packages keep their own licences: see THIRD_PARTY.md
ARG DECODER_IMAGE
RUN <<'EOF'
set -eu
case "$DECODER_IMAGE" in
    empty-decoders|invented-decoders) set -- rtl-433 ;;
    invented-release) set -- xvfb xauth ;;
    *@sha256:*)
        # Check overrides independently of the default. This public index pins
        # both architectures approved by the source gate.
        approved='ghcr.io/m7kni/airsweeper-decoder-inputs@sha256:afeacfe3e3959fdc56442bbed45ee92650915dc00d4340d58626da1ee5a74528'
        test "$DECODER_IMAGE" = "$approved" || { echo 'unapproved decoder digest' >&2; exit 1; }
        set -- rtl-433 xvfb xauth ;;
    *) echo 'expected a pinned decoder image' >&2; exit 1 ;;
esac
# Record the source versions for all added packages, including Xvfb dependencies,
# before the source collector installs any of its own tools.
sources() {
    dpkg-query -W -f='${source:Package}=${source:Version}\n' > /tmp/packages
    LC_ALL=C sort -u /tmp/packages > "$1"
}
sources /tmp/before
apt-get update
apt-get install -y --no-install-recommends libairspy0 libmp3lame0 "$@" rtl-sdr soapysdr0.8-module-bladerf tini \
    libasound2t64 libhackrf0 g++ libsoapysdr-dev
for package in libasound2t64 libhackrf0 g++ libsoapysdr-dev; do
    test -s "/usr/share/doc/$package/copyright"
done
sources /tmp/after
mkdir -p /usr/share/doc/airsweeper
LC_ALL=C comm -13 /tmp/before /tmp/after > /usr/share/doc/airsweeper/added-sources
rm /tmp/packages /tmp/before /tmp/after
rm -rf /var/lib/apt/lists/*
python -m pip uninstall -y --root-user-action=ignore pip
rm -rf "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')/ensurepip"
install -d -o 10001 -g 10001 /data
EOF
COPY --from=radios /radio-out/ /
COPY --from=decoders /out/ /usr/local/
COPY --from=decoders /notices/ /usr/share/doc/airsweeper/decoders/
RUN ldconfig
COPY --from=build /opt/airsweeper /opt/airsweeper
COPY --from=ffmpeg /ffmpeg/ffmpeg /usr/local/bin/
COPY --from=ffmpeg /ffmpeg/COPYING.LGPLv2.1 /ffmpeg/LICENSE.md /usr/share/doc/ffmpeg/
COPY LICENSE THIRD_PARTY.md /usr/share/doc/airsweeper/
# Mount rather than inherit the input: never import its environment, user or
# system files. Only copy the reviewed tree, after ldconfig has finished.
ARG TARGETARCH
RUN --network=none --mount=from=decoder-input,target=/input --mount=target=/context <<'EOF'
set -eu
if [ "$DECODER_IMAGE" = empty-decoders ]; then exit 0; fi
cd /input/opt/decoders
test -f run
test -x run
test -d bin
for wrapper in bin/*; do
    test -f "$wrapper"
    test -x "$wrapper"
done
case "$TARGETARCH" in
    amd64) machine=x86_64 ;;
    arm64) machine=aarch64 ;;
    *) echo 'unsupported decoder architecture' >&2; exit 1 ;;
esac
lib=/usr/lib/$machine-linux-gnu
test -d root/usr/share/satdump
test -d "root$lib/satdump"
ln -sT /opt/decoders/root/usr/share/satdump /usr/share/satdump
mkdir -p "$lib"
ln -sT "/opt/decoders/root$lib/satdump" "$lib/satdump"
mkdir /opt/decoders
cp -a --no-preserve=ownership . /opt/decoders/
chmod -R go-w,a-s /opt/decoders
if [ "$DECODER_IMAGE" != invented-decoders ]; then
    test -x /opt/decoders/bin/ffmpeg-video
    test -x /opt/decoders/bin/rtl_433
    if [ "$DECODER_IMAGE" = invented-release ]; then test ! -e /usr/bin/rtl_433; fi
fi
case "$DECODER_IMAGE" in
    *@sha256:*)
        # Pin the exported inventory alongside the image pin above. Checking
        # selected files alone cannot authorise the wrappers or libraries.
        manifest_sha256='816221506e3df39dad9a1cae6f121e91283aaae693e5d8b165aec717fc095e4b'
        cd /tmp
        /usr/local/bin/python -IS /context/tools/decoder_manifest.py \
            /context/deploy/decoder-sources/manifest.toml > decoder-manifest.json
        echo "$manifest_sha256  decoder-manifest.json" > manifest.sha256
        sha256sum --check --strict manifest.sha256
        cp /context/tools/decoder_payload.py /tmp/decoder_payload.py
        /usr/local/bin/python -IS /tmp/decoder_payload.py --manifest /tmp/decoder-manifest.json \
            --image-root / --arch "$TARGETARCH"
        rm decoder-manifest.json decoder_payload.py manifest.sha256
        # The candidate changes sensor results. Verify the entire input first,
        # then omit both files before this layer is committed. Keep Debian's.
        rm /opt/decoders/bin/rtl_433 /opt/decoders/root/usr/local/bin/rtl_433
        test -x /usr/bin/rtl_433
        test -z "$(find /opt/decoders -name rtl_433 -print -quit)"
        # The benchmark opens an X display even for file input. Give just this
        # process a temporary display and the reviewed font already in SatDump.
        test -s /usr/share/satdump/resources/fonts/font.ttf
        printf '%s\n' '<fontconfig><dir>/usr/share/satdump/resources/fonts</dir></fontconfig>' > /etc/fldigi-fonts.conf
        cat > /usr/local/bin/fldigi-benchmark <<'SH'
#!/bin/sh
export FONTCONFIG_FILE=/etc/fldigi-fonts.conf
exec /usr/bin/xvfb-run -a /opt/decoders/bin/fldigi-benchmark "$@"
SH
        chmod 755 /usr/local/bin/fldigi-benchmark ;;
esac
# Expose only the reviewed package to isolated app Python, after verification.
# The parser's default path also works without a container-wide environment override.
if [ "$DECODER_IMAGE" != invented-decoders ]; then
    /opt/airsweeper/bin/python3 -IS /context/tools/decoder_python_links.py /
fi
EOF
ENV PATH=/opt/airsweeper/bin:$PATH:/opt/decoders/bin \
    PYTHONUNBUFFERED=1 \
    AIRSWEEPER_DATA=/data \
    AIRSWEEPER_LISTEN=0.0.0.0
USER 10001:10001
# Check the installed module search path and the compiler used at opt-in.
# Loading factories does not enumerate or open any devices.
RUN --network=none <<'EOF'
set -eu
g++ -std=c++17 -x c++ - -lSoapySDR -o /tmp/check-radio <<'CPP'
#include <SoapySDR/Modules.hpp>
#include <SoapySDR/Registry.hpp>
int main() {
    SoapySDR::loadModules();
    const auto factories = SoapySDR::Registry::listMakeFunctions();
    return !factories.count("hackrf") || factories.count("sdrplay");
}
CPP
/tmp/check-radio
rm /tmp/check-radio
EOF
VOLUME /data
EXPOSE 8080
# an interrupt lets a recording that has started be put away properly
STOPSIGNAL SIGINT
ENTRYPOINT ["tini", "--", "python", "/opt/radio/start.py"]
CMD ["run"]

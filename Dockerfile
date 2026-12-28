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

FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
LABEL org.opencontainers.image.source=https://github.com/m7kni/airsweeper \
      org.opencontainers.image.description="Sweeps radio spectrum and works out what every signal is"
# Debian radio packages keep their own licences: see THIRD_PARTY.md
RUN apt-get update && \
    apt-get install -y --no-install-recommends libairspy0 libmp3lame0 rtl-433 rtl-sdr soapysdr0.8-module-bladerf tini && \
    rm -rf /var/lib/apt/lists/* && \
    python -m pip uninstall -y --root-user-action=ignore pip && \
    rm -rf "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')/ensurepip" && \
    install -d -o 10001 -g 10001 /data
COPY --from=build /opt/airsweeper /opt/airsweeper
COPY --from=ffmpeg /ffmpeg/ffmpeg /usr/local/bin/
COPY --from=ffmpeg /ffmpeg/COPYING.LGPLv2.1 /ffmpeg/LICENSE.md /usr/share/doc/ffmpeg/
COPY LICENSE THIRD_PARTY.md /usr/share/doc/airsweeper/
ENV PATH=/opt/airsweeper/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    AIRSWEEPER_DATA=/data \
    AIRSWEEPER_LISTEN=0.0.0.0
USER 10001:10001
VOLUME /data
EXPOSE 8080
# an interrupt lets a recording that has started be put away properly
STOPSIGNAL SIGINT
ENTRYPOINT ["tini", "--", "airsweeper"]
CMD ["run"]

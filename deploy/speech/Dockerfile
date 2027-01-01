# Build from the checkout root. The separate prepare target never serves calls.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS build-python
COPY --from=uv /uv /bin/uv
WORKDIR /speech

FROM build-python AS prepare
COPY deploy/speech/export.lock ./
RUN uv pip install --require-hashes --only-binary :all: --system --no-cache -r export.lock && optimum-cli export openvino --help >/dev/null
COPY deploy/speech/models.py deploy/speech/sources.sha256 ./
ENV HOME=/tmp HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 OPENVINO_TELEMETRY_DISABLED=1 \
    TOKENIZERS_PARALLELISM=false OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=2 OMP_NUM_THREADS=2
USER 10001:10001
ENTRYPOINT ["nice", "-n", "19", "python", "models.py"]

FROM build-python AS libraries
COPY deploy/speech/libraries.lock deploy/speech/libraries.py ./
RUN python libraries.py

# Both worker interpreters use uv for installation. Neither needs pip or its bootstrap wheel.
FROM build-python AS model-python
RUN python -m pip uninstall -y pip && rm -r /usr/local/lib/python3.12/ensurepip

FROM model-python AS model
COPY deploy/speech/runtime.lock ./
# Do not redistribute the optional bundled FFmpeg. Build the MP3 reader below.
RUN uv pip install --require-hashes --only-binary :all: --system --no-cache -r runtime.lock && \
    rm -f /usr/local/lib/python3.12/site-packages/imageio_ffmpeg/binaries/ffmpeg-*

FROM python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS job-python
RUN python -m pip uninstall -y pip && rm -r /usr/local/lib/python3.15/ensurepip

FROM job-python AS job
COPY --from=uv /uv /bin/uv
WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN UV_PROJECT_ENVIRONMENT=/opt/job UV_PYTHON=/usr/local/bin/python UV_PYTHON_DOWNLOADS=never \
    uv sync --locked --no-dev --extra openvino --no-editable --no-cache

FROM job-python AS audio
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gcc libc6-dev make nasm xz-utils
COPY deploy/speech/fetch-ffmpeg.sh /fetch-ffmpeg.sh
RUN archive=$(sh /fetch-ffmpeg.sh /tmp) && mv "/tmp/$archive" /ffmpeg.tar.xz
WORKDIR /audio
RUN tar -xJf /ffmpeg.tar.xz --strip-components=1 && \
    ./configure --toolchain=hardened --disable-everything --disable-autodetect --disable-network \
      --disable-debug --disable-doc --disable-avdevice --disable-swscale --disable-ffplay --disable-ffprobe \
      --enable-protocol=pipe --enable-demuxer=mp3 --enable-decoder=mp3float \
      --enable-filter=aresample --enable-muxer=pcm_s16le --enable-encoder=pcm_s16le && \
    make -j4 ffmpeg

FROM job-python AS worker
RUN echo /opt/model/lib > /etc/ld.so.conf.d/model.conf && ionice -c 3 true
COPY --from=audio /audio/ffmpeg /usr/local/bin/
COPY --from=audio /audio/COPYING.LGPLv2.1 /audio/LICENSE.md /usr/share/doc/ffmpeg/
COPY --from=job /opt/job /opt/job
WORKDIR /speech
COPY LICENSE deploy/speech/sources.sha256 ./
COPY deploy/speech/service.py deploy/speech/models.py ./
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 OTEL_SDK_DISABLED=true HF_HUB_OFFLINE=1 \
    OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 OMP_NUM_THREADS=1

FROM worker AS nvidia
COPY --from=model-python /usr/local/ /opt/model/
COPY --from=uv /uv /bin/uv
COPY deploy/speech/nvidia.lock deploy/speech/nvidia_runtime.py ./
# The isolated model interpreter can read the verified, privately installed packages.
# No NVIDIA libraries, wheels or weights are downloaded when building the image.
RUN ldconfig && echo /models/current/packages > /opt/model/lib/python3.12/site-packages/runtime.pth
USER 10001:10001
ENTRYPOINT ["nice", "-n", "19", "ionice", "-c", "3", "/opt/job/bin/python", "service.py", "--backend", "nvidia"]
CMD ["--watch"]

FROM worker AS runtime
COPY --from=libraries /libraries/ /
COPY --from=model /usr/local/ /opt/model/
COPY deploy/speech/runtime.lock deploy/speech/libraries.lock ./
RUN ldconfig
USER 10001:10001
ENTRYPOINT ["nice", "-n", "19", "ionice", "-c", "3", "/opt/job/bin/python", "service.py"]
CMD ["--watch"]

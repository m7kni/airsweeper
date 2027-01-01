set shell := ["bash", "-euo", "pipefail", "-c"]

# List the recipes
default:
    @just --list

# Create the dev virtualenv and install the leak-gate git hooks
setup: hooks
    uv sync --locked --group dev

# Install the optional waveform CPU environment separately from the viewer
[group('dev')]
setup-waveform:
    uv venv --project tools/waveform --allow-existing tools/waveform/.venv
    uv pip sync --python tools/waveform/.venv/bin/python --only-binary :all: --require-hashes tools/waveform/requirements.lock

# Refit the local waveform projection on invented samples
[group('build')]
build-waveform:
    OPENBLAS_NUM_THREADS=1 uv run --locked python -m tools.waveform.model export

# Compare held-out synthetic matches with physical descriptors alone
[group('check')]
check-waveform:
    OPENBLAS_NUM_THREADS=1 uv run --locked python -m tools.waveform.model check

# Generate the operator decoder page; pass --check to verify it instead
[group('build')]
[positional-arguments]
decoder-page *ARGS:
    uv run --locked python -m tools.decoder_page "$@"

# Format Python and this file
[group('dev')]
fmt:
    uv run --locked ruff format .
    just --fmt

# Check the formatting
[group('check')]
fmt-check:
    uv run --locked ruff format --check .
    just --fmt --check

# Lint Python and check that the page's scripts parse
[group('check')]
lint:
    uv run --locked ruff check .
    for f in $(find src tests -name '*.js' -o -name '*.mjs'); do node --check "$f"; done

# Check the types
[group('check')]
typecheck:
    uv run --locked ty check src tests

# Run the tests
[group('check')]
test: test-leak
    OPENBLAS_NUM_THREADS=1 uv run --locked python -m pytest -q -n auto

# Exercise the leak scanner with the standard library alone
[group('check')]
test-leak:
    python3 -m unittest discover -s bin -p 'test_leak_scan.py'

# Run one share of the ordinary tests in CI. The database jobs own the remaining files.
[group('check')]
test-share share:
    TEST_PARADEDB=0 OPENBLAS_NUM_THREADS=1 uv run --locked python -m tests.shares {{ quote(share) }} -n auto --maxschedchunk=4

# Run the ParadeDB tests with Docker and FFmpeg: all files, or a share such as 2/4
[group('check')]
test-search share="1/1":
    TEST_PARADEDB=1 OPENBLAS_NUM_THREADS=1 uv run --locked --extra search python -m tests.shares {{ quote(share) }} -n 2 --dist loadfile

# Start the current viewer on the previous main database and on the layout before 0105
[group('check')]
test-rolling base="HEAD^1":
    UPGRADE_BASE=$(git rev-parse --verify --end-of-options {{ quote(base) }}^{commit}) && TEST_PARADEDB=1 OPENBLAS_NUM_THREADS=1 UPGRADE_BASE="$UPGRADE_BASE" uv run --locked --extra search python -m pytest -q tests/viewer/rolling.py

# Check an exported replica against an isolated pg_duckdb container
[group('check')]
test-archive:
    TEST_PARADEDB=1 uv run --locked --extra archive python -m pytest -q tests/viewer/archive_duckdb.py

# Check the rates of idle radios in an explicit local configuration
[group('dev')]
[positional-arguments]
hil-check *args:
    @.venv/bin/python -m tools.private_checks hil "$@"

# Replay local SigMF recordings against an explicit list of expected types
[group('dev')]
[positional-arguments]
corpus-check *args:
    @.venv/bin/python -m tools.private_checks corpus "$@"

# Start an isolated viewer with the invented evening and a synthetic live radio
[group('dev')]
viewer-dev:
    uv --no-config run --locked --extra search python -m tools.viewer.dev

# Smoke-test the developer viewer, live spectrum and database cleanup
[group('check')]
test-viewer-dev:
    uv --no-config run --locked --extra search --with playwright==1.66.1 python -m tools.viewer.dev --smoke

# Prove the invented browser demo and live publication in headless Chromium
[group('check')]
test-viewer-demo:
    OPENBLAS_NUM_THREADS=1 uv run --locked --extra search --with playwright==1.66.1 python -m tools.viewer.demo_smoke

# Prove the waterfalls in headless Chromium (install Playwright's Chromium first)
[group('check')]
check-waterfall:
    uv run --locked --with playwright==1.66.1 python -m tools.check_waterfall

# Prove the recording-to-call search in headless Chromium
[group('check')]
check-recording-calls:
    uv run --locked --with playwright==1.66.1 python -m tools.check_recording_calls

# Prove table filtering and CSV downloads in headless Chromium
[group('check')]
check-table-filters:
    uv run --locked --with playwright==1.66.1 python -m tools.check_table_filters

# Prove spectrum Back and band names in headless Chromium
[group('check')]
check-spectrum-bands:
    uv run --locked --with playwright==1.66.1 python -m tools.check_spectrum_bands

# Open an invented survey export offline in headless Chromium
[group('check')]
check-survey-export:
    uv run --locked --with playwright==1.66.1 python -m tools.check_survey_export

# Drive the viewer in headless Chromium with invented data: one check by name, or all
[group('check')]
viewer-check *ARGS:
    uv run --locked --with playwright==1.66.1 python -m tools.viewer.run {{ ARGS }}

# Run one share of the viewer checks, for example 2/4
[group('check')]
viewer-check-share share:
    python3 tools/viewer/share.py {{ quote(share) }}

# Run two independent database and browser processes on one runner
[group('check')]
[parallel]
viewer-check-pair first second: (viewer-check-share first) (viewer-check-share second)

# Open every viewer page once on the invented evening in Chromium
[group('check')]
viewer-smoke:
    uv run --locked --with playwright==1.66.1 python -m tools.viewer.smoke

# Prove that a keyboard check fails when it used the pointer
[group('check')]
viewer-check-pointer:
    uv run --locked --with playwright==1.66.1 python -m pytest -q -n 0 tests/viewer/test_pointer.py

# Time the viewer's queries on 70 million invented rows (by hand: needs about 80 GB of disk)
[group('check')]
viewer-scale *ARGS:
    uv run --locked python -m tools.viewer.scale {{ ARGS }}

# Everything that must pass before a commit
[group('check')]
check: fmt-check lint typecheck test leak

# Run the CI benchmark profile
[group('check')]
bench *ARGS:
    uv run --locked airsweeper bench {{ ARGS }}

# Measure examine cost per candidate on a fixed synthetic busy slice
[group('check')]
bench-busy *ARGS:
    uv run --locked python tools/bench_busy.py {{ ARGS }}

# Measure a family of detectors in the image, which has rtl_433 as CI does, and write its quality file
[group('check')]
[script("bash")]
quality family: image
    set -euo pipefail
    data=/opt/airsweeper/lib/python3.15/site-packages/airsweeper/data/quality
    docker run --rm --user "$(id -u):$(id -g)" --volume "$PWD/src/airsweeper/data/quality:$data" airsweeper:dev \
        bench --family {{ family }} --profile full --update-quality

# Print source mappings offline. Add --output NEW_DIRECTORY to fetch pinned archives.
[group('build')]
[positional-arguments]
decoder-upstream *args:
    @uv run --locked --offline python tools/decoder_upstream.py "$@"

# Link a standalone Linux launcher from a trusted local DSD-FME build
[group('build')]
decoder-pool directory output:
    python3 tools/build_dsd_pool.py "{{ directory }}" "{{ output }}"

# Trim pinned mbelib-neo and SatDump sources into a new directory for approval
[group('build')]
decoder-trim inputs output lock="deploy/decoder-sources/upstream.json":
    uv run --locked python tools/decoder_trim.py {{ quote(inputs) }} {{ quote(output) }} --lock {{ quote(lock) }}

# Link both Linux readers with an isolated copy of mbelib-neo
[group('build')]
decoder-neo directory prefix output:
    python3 tools/build_voice.py "{{ directory }}" "{{ prefix }}" "{{ output }}"

# Build the container image for this machine
[group('build')]
image:
    docker build --tag airsweeper:dev .

# Export only selected accepted results from a read-only offline queue
[group('infra')]
export-acceptance plan release stems expected dsn_file output:
    uv run --locked --extra search python -m tools.export_acceptance --plan {{ quote(plan) }} --release {{ quote(release) }} --stems {{ quote(stems) }} --expected {{ quote(expected) }} --dsn-file {{ quote(dsn_file) }} --output {{ quote(output) }}

# Create a private two-node project from a local image built with the repository Dockerfile
[group('infra')]
cluster-setup directory image="airsweeper:dev":
    python3 deploy/cluster/setup.py {{ quote(directory) }} {{ quote(image) }}

# With Docker Compose, kill a worker and compare the shared results with a local harvest
[group('check')]
test-cluster image="airsweeper:dev":
    python3 -u tools/check_cluster.py {{ quote(image) }}

# Run the image's invented demo beside a disposable database, without network access
[group('build')]
[script("bash")]
image-demo tag="airsweeper:dev":
    set -euo pipefail
    database_image=$(python3 src/airsweeper/viewer/database_image.py)
    name=airsweeper-image-demo-$$-$RANDOM
    database=$name-db
    demo=$name-viewer
    cleanup() {
        status=$?
        if [ "$status" != 0 ] && [ -n "${app:-}" ]; then
            docker inspect --format 'Image demo state and exit code: {{{{.State.Status}} {{{{.State.ExitCode}}' "$app" >&2 || true
            docker logs --tail 30 "$demo" >&2 || true
        fi
        docker rm --force --volumes "$demo" "$database" >/dev/null 2>&1 || true
    }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    POSTGRES_PASSWORD=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
    AIRSWEEPER_DEMO_SIDECAR=$POSTGRES_PASSWORD
    export POSTGRES_PASSWORD AIRSWEEPER_DEMO_SIDECAR
    db=$(docker run -d --pull never --network none --name "$database" -e POSTGRES_PASSWORD \
        -e POSTGRES_DB=airsweeper_demo "$database_image" -c listen_addresses=127.0.0.1)
    app=$(docker run -d --pull never --network "container:$db" --name "$demo" \
        -e AIRSWEEPER_DEMO_SIDECAR {{ quote(tag) }} demo --check)
    mounts='{{{{range .Mounts}}{{{{if eq .Type "volume"}}{{{{println .Name}}{{{{end}}{{{{end}}'
    volumes=$(docker inspect --format "$mounts" "$db" "$app")
    test -n "$volumes"
    docker exec -i "$app" python - <<'PY'
    from urllib.error import HTTPError, URLError
    from urllib.request import ProxyHandler, build_opener
    import json, time

    http = build_opener(ProxyHandler({}))

    def get(path, timeout=5):
        with http.open("http://127.0.0.1:8080/" + path, timeout=timeout) as response:
            return json.load(response)

    last = "no request made"
    deadline = time.monotonic() + 240
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            get("readyz", min(5, remaining))
            break
        except (HTTPError, URLError, TimeoutError) as error:
            last = str(error)[:200] or type(error).__name__
            time.sleep(max(0, min(1, deadline - time.monotonic())))
    else:
        raise SystemExit(f"Image demo: /readyz not ready after 240 seconds. Last error: {last}")
    sweep = get("api/v1/sweep")
    assert sweep["cells"] and sweep["snapshot"]["main"] > 0
    assert any(row["label"] == "Bare carrier" for row in get("api/v1/detectors")["types"])
    recording = get("api/v1/recordings")["recordings"][0]
    assert recording["receiver"] == "synthetic"
    assert get(f"api/v1/recordings/{recording['recording']}/spectrum")["source"] == "stored"
    print("Image demo served sweep, detectors and invented recordings from PostgreSQL.")
    PY
    docker stop --timeout 30 "$app" >/dev/null
    test "$(docker wait "$app")" = 0
    docker rm --volumes "$app" >/dev/null
    docker rm --force --volumes "$db" >/dev/null
    remaining=$(docker volume ls --quiet)
    for volume in $volumes; do
        if grep -Fxq "$volume" <<<"$remaining"; then
            echo "Image demo left a volume behind." >&2
            exit 1
        fi
    done
    echo "Image demo exited cleanly and removed both containers and their volumes."

# Run tests against the installed decoders, then the viewer from the image beside a database
[group('build')]
[script("bash")]
image-test tag="airsweeper:dev":
    set -euo pipefail
    # Prepare once: docker build --target image-test-tools --output type=local,dest=.venv/image-test .
    # Also pre-load the ParadeDB image named in tools/viewer/image_smoke.sh.
    docker run --rm --user root --network none --pull never --volume "$PWD/tests:/work/tests:ro" \
        --mount "type=bind,src=$PWD/.venv/image-test,dst=/tmp/dev,readonly" \
        --workdir /work --entrypoint bash {{ quote(tag) }} -ec '
        if ! command -v rtl_433 >/dev/null; then
            echo "image-test: rtl_433 is not on PATH in the image" >&2
            exit 1
        fi
        PYTHONPATH=/tmp/dev:/work python -m pytest -q -p no:cacheprovider \
            tests/detectors/test_sensors.py tests/test_listen_home.py tests/test_listen_sensors.py tests/test_listen_devices.py \
            tests/image_paging.py
    '
    tools/viewer/image_smoke.sh {{ quote(tag) }}

# Use the installed CLI and both offline helpers with invented recordings.
[group('build')]
[script("bash")]
image-decoders tag="airsweeper:dev":
    set -euo pipefail
    docker run --rm --network none --pull never --mount "type=bind,src=$PWD/tools/check_decoders.py,dst=/check_decoders.py,readonly" \
        --entrypoint python {{ quote(tag) }} /check_decoders.py

# Exercise every candidate in the local release image, without devices, mounts or pulls.
[group('build')]
[script("bash")]
image-decoder-samples tag="airsweeper:dev":
    set -euo pipefail
    docker run --rm -i --network none --pull never --read-only --tmpfs /tmp:size=512m \
        --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 --memory 3g \
        --env HOME=/tmp --env OPENBLAS_NUM_THREADS=1 --env MALLOC_ARENA_MAX=2 \
        --entrypoint python {{ quote(tag) }} -I - < tools/decoder_samples.py

# Build on each native platform with only the tiny local decoder fixture.
[group('build')]
[script("bash")]
image-bundle:
    set -euo pipefail
    empty=$(docker build --quiet --build-arg DECODER_IMAGE=empty-decoders .)
    docker run --rm --network none --pull never --entrypoint sh "$empty" -ec '
        test ! -e /opt/decoders
        grep -q '^rtl-433=' /usr/share/doc/airsweeper/added-sources
        test ! -L /usr/share/satdump
        test ! -L /usr/lib/satdump
        test ! -L "/usr/lib/$(uname -m)-linux-gnu/satdump"
        airsweeper --help >/dev/null
    '
    image=$(docker build --quiet --build-arg DECODER_IMAGE=invented-decoders .)
    docker run --rm --network none --pull never --entrypoint sh "$image" -ec '
        machine=$(uname -m)
        echo "Checking decoder layout on $machine"
        test "$(id -u)" = 10001
        test -x /opt/decoders/run
        test "$(readlink /usr/share/satdump)" = /opt/decoders/root/usr/share/satdump || {
            echo "unexpected SatDump data link" >&2; exit 1
        }
        test "${PATH##*:}" = /opt/decoders/bin
        test ! -w /opt/decoders/bin/probe
        test "$(command -v probe)" = /opt/decoders/bin/probe
        test "$(probe "invented sample")" = "invented sample"
        test ! -L /usr/lib/satdump
        test "$(readlink "/usr/lib/$machine-linux-gnu/satdump")" = "/opt/decoders/root/usr/lib/$machine-linux-gnu/satdump" || {
            echo "unexpected SatDump plugin link" >&2; exit 1
        }
        test "${LD_LIBRARY_PATH-unset}" = unset
        test "${PYTHONPATH-unset}" = unset
        test "$(command -v python)" = /opt/airsweeper/bin/python
        test "$(command -v ffmpeg)" = /usr/local/bin/ffmpeg
        test "$(command -v rtl_433)" = /usr/bin/rtl_433
        test "$(command -v meshcore-phy)" = /usr/local/bin/meshcore-phy
        test "$(command -v decode_acars_apps)" = /usr/local/bin/decode_acars_apps
        python -c "import airsweeper, sys; assert not any(p.startswith(\"/opt/decoders\") for p in sys.path)"
        ffmpeg -version >/dev/null
        airsweeper --help >/dev/null
    '

    # Exercise the replacement tools without any external decoder input.
    release=$(docker build --quiet --build-arg DECODER_IMAGE=invented-release .)
    docker run --rm --network none --pull never --read-only --tmpfs /tmp --entrypoint sh "$release" -ec '
        test "$(id -u)" = 10001
        test ! -e /usr/bin/rtl_433
        grep -q '^xauth=' /usr/share/doc/airsweeper/added-sources
        grep -q '^xorg-server=' /usr/share/doc/airsweeper/added-sources
        test "$(command -v rtl_433)" = /opt/decoders/bin/rtl_433
        test "$(rtl_433 invented)" = invented
        test "$(command -v ffmpeg-video)" = /opt/decoders/bin/ffmpeg-video
        test "$(xvfb-run -a ffmpeg-video invented)" = invented
        test "$(command -v ffmpeg)" = /usr/local/bin/ffmpeg
        ffmpeg -version >/dev/null
        test "$(command -v python)" = /opt/airsweeper/bin/python
        test "${LD_LIBRARY_PATH-unset}" = unset
        test "${PYTHONPATH-unset}" = unset
        airsweeper --help >/dev/null
    '

    docker run --rm -i --network none --pull never --read-only --tmpfs /tmp --entrypoint python3 \
        "$release" -I - < tools/decoder_python_check.py

    # Keep the native runtime and select only the other invented layout.
    case $(docker run --rm --network none --pull never --entrypoint uname "$empty" -m) in
        aarch64) other=amd64; machine=x86_64 ;;
        x86_64) other=arm64; machine=aarch64 ;;
        *) exit 1 ;;
    esac
    alternate=$(docker build --quiet --build-arg TARGETARCH="$other" --build-arg DECODER_IMAGE=invented-decoders .)
    echo "Checking $machine decoder paths with the native shell"
    docker run --rm --network none --pull never --entrypoint probe "$alternate" "invented sample" "$machine"

# Prove the demo and the installed tools in separate containers on the same image
[group('build')]
[script("bash")]
image-check tag:
    set -euo pipefail
    # The viewer cannot listen until the full synthetic sweep has been analysed.
    # Give it the runner's CPUs, then run both other checks even if the demo failed.
    status=0
    just image-demo {{ quote(tag) }} || status=$?
    just _image-tools {{ quote(tag) }}
    exit "$status"

[parallel]
_image-tools tag: (image-test tag) (image-decoders tag)

# Move only the selected speech tag inside the publisher's shared lock
[group('release')]
[script("bash")]
speech-promote:
    set -euo pipefail
    tag=${SPEECH_TAG-speech}
    [[ $tag == speech || $tag == speech-nvidia ]]
    [[ $DIGEST =~ ^sha256:[0-9a-f]{64}$ && $GITHUB_SHA =~ ^[0-9a-f]{40}$ ]]
    revision() {
        docker buildx imagetools inspect --format '{{{{json .Image}}' "$1" | jq -er '
            (if has("config") then [.] else [.[]] end)
            | map(.config.Labels["org.opencontainers.image.revision"]) | unique
            | select(length == 1) | .[0] | strings | select(test("^[0-9a-f]{40}$"))'
    }
    candidate=$(revision "$IMAGE@$DIGEST")
    test "$candidate" = "$GITHUB_SHA"
    current=$(revision "$IMAGE:main")
    if [[ $current != "$candidate" ]]; then
        echo "Not moving $tag: main is at $current"
        exit 0
    fi
    oras tag "$IMAGE@$DIGEST" "$tag"

# Collect the corresponding source and notices before publishing either worker
[group('release')]
[script("bash")]
speech-sources:
    set -euo pipefail
    mkdir -p dist/speech
    git archive HEAD LICENSE README.md THIRD_PARTY.md deploy/speech src pyproject.toml uv.lock > dist/speech/build.tar
    tar -tf dist/speech/build.tar | awk '/\.(whl|safetensors|bin|onnx|pt)$/ {bad=1} END {exit bad}'
    # Do not collect a different pin from the one shipped in build.tar.
    tar -xOf dist/speech/build.tar deploy/speech/fetch-ffmpeg.sh | cmp - deploy/speech/fetch-ffmpeg.sh
    ffmpeg=$(sh deploy/speech/fetch-ffmpeg.sh dist/speech)
    docker run --rm --network none --entrypoint bash speech:ci -euo pipefail -c '
        cd /
        find usr/share/doc opt/model opt/job -type f \( -path "usr/share/doc/*" -o \
            -iname "licen*" -o -iname "notice*" -o -iname "copying*" -o -path "*/licenses/*" \) \
            -print0 | tar -c --null -T -' > dist/speech/notices.tar
    # Name each attachment explicitly: never sweep up a previous build or private inputs.
    files=(build.tar notices.tar "$ffmpeg")
    if [[ ${SPEECH_TAG-speech} != speech ]]; then
        tar -cf dist/speech-sources.tar -C dist/speech "${files[@]}"
        exit 0
    fi
    # Only Intel uses the libraries stage, which extracts .debs without registering them with dpkg.
    # Debian pool directories give source names, not binary package names.
    awk -F/ '/^amd64 https:\/\/deb.debian.org\// {split($NF, a, "_"); print $(NF-1) "=" a[2]}' \
        deploy/speech/libraries.lock | sort -u > dist/speech/packages
    test -s dist/speech/packages
    docker run --rm -i --user root --entrypoint bash speech:ci -euo pipefail -c '
        sed -i "s/^Types: deb$/Types: deb deb-src/" /etc/apt/sources.list.d/debian.sources
        apt-get update -qq >&2
        mkdir /tmp/sources && cd /tmp/sources
        xargs apt-get source -qq --only-source --download-only >&2
        tar -c .' < dist/speech/packages > dist/speech/debian.tar
    tar -cf dist/speech-sources.tar -C dist/speech "${files[@]}" packages debian.tar

# Check both local decoder images against an independently reviewed source release
[group('release')]
[positional-arguments]
decoder-gate *args:
    @uv run --locked --offline python -m tools.decoder_gate "$@"

# Check the decoder source selection before collecting an approved release
[group('release')]
[positional-arguments]
decoder-stage manifest *args:
    @uv run --locked --offline python -m tools.decoder_stage "$@"

# Plan decoder sources, or collect with an approval file and new output directory
[group('release')]
[positional-arguments]
decoder-sources manifest *args:
    @uv run --locked python -m tools.decoder_sources "$@"

# Fetch the source of the programs in an image, for a release
[group('release')]
[script("bash")]
image-sources tag="airsweeper:dev":
    set -euo pipefail
    mkdir -p dist
    # FFmpeg is built from its own release, which the Dockerfile names with its checksum
    read -r sum url < <(sed -n 's/^ADD --checksum=sha256:\([0-9a-f]*\) \(https:[^ ]*\) .*/\1 \2/p' Dockerfile)
    docker run --rm --user root --env sum="$sum" --env url="$url" --entrypoint bash {{ tag }} -euo pipefail -c '
        sed -i "s/^Types: deb$/Types: deb deb-src/" /etc/apt/sources.list.d/debian.sources
        apt-get update -qq >&2
        apt-get install -y -qq --no-install-recommends curl dpkg-dev >&2
        mkdir /tmp/sources && cd /tmp/sources
        set -- rtl-sdr librtlsdr0 libairspy0 libsoapysdr0.8 soapysdr0.8-module-bladerf libbladerf2 libusb-1.0-0 libmp3lame0 tini
        added=/usr/share/doc/airsweeper/added-sources
        if [ ! -f "$added" ]; then
            # Standalone images from before the package inventory.
            added=/dev/null
            set -- "$@" rtl-433
        fi
        dpkg-query -W -f "\${source:Package}=\${source:Version}\n" "$@" |
            sort -u - "$added" | xargs apt-get source -qq --download-only >&2
        curl -fsSLO "$url"
        echo "$sum  ${url##*/}" | sha256sum -c >&2
        tar -c .' > dist/debian-sources.tar
    tar -tf dist/debian-sources.tar

# Print the format 1 decoder manifest for the payload verifier and source collector
[group('release')]
decoder-manifest inventory="deploy/decoder-sources/manifest.toml":
    @uv run --locked --offline python -m tools.decoder_manifest {{ quote(inventory) }}

# Install the leak-gate git hooks
[group('dev')]
[script("bash")]
hooks:
    set -euo pipefail
    if [ -n "$(git config --get core.hooksPath || true)" ]; then echo "core.hooksPath is set; unset it" >&2; exit 1; fi
    dir="$(git rev-parse --git-path hooks)"
    mkdir -p "$dir"
    for hook in pre-commit commit-msg pre-push; do install -m 0755 "hooks/$hook" "$dir/$hook"; done

# Scan the tree and the history for things that must not be public
[group('check')]
[script("bash")]
leak:
    set -euo pipefail
    if [ -n "$(git config --get core.hooksPath || true)" ]; then echo "core.hooksPath is set; unset it" >&2; exit 1; fi
    dir="$(git rev-parse --git-path hooks)"
    for hook in pre-commit commit-msg pre-push; do
      cmp -s "hooks/$hook" "$dir/$hook" && [ -x "$dir/$hook" ] || { echo "hook $hook missing or stale; run just setup" >&2; exit 1; }
    done
    flag=()
    if [ "${LEAK_SCAN_PUBLIC_ONLY:-}" = "1" ]; then flag=(--public-only); fi
    python3 bin/leak-scan --path . ${flag[@]+"${flag[@]}"}
    python3 bin/leak-scan --history ${flag[@]+"${flag[@]}"}

# Check private golden IQ slices or pinned CU8 counts (format in tools/reference_iq.py)
[group('dev')]
reference-iq manifest:
    @uv run --locked --offline python -m tools.reference_iq {{ quote(manifest) }}

# Extract private narrowband slices and a matching manifest entry
[group('dev')]
reference-iq-extract *args:
    @uv run --locked --offline python -m tools.reference_iq extract {{ args }}

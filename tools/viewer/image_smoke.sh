#!/usr/bin/env bash
# Run the viewer from an image as docs/viewer/deploy.md says, beside a throwaway database with
# invented rows, and check what the guide promises. Usage: image_smoke.sh [image]
set -euo pipefail

image=${1:-airsweeper:dev}
here=$(cd "$(dirname "$0")/../.." && pwd)
name=airsweeper-smoke-$$
work=$(mktemp -d)
secret=smoke$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')

say() { printf 'image-smoke: %s\n' "$*"; }
fail() { say "FAILED: $*" >&2; exit 1; }
compose() { docker compose --project-directory "$work" --project-name "$name" "$@"; }
sql() { docker exec -i "$name-db" psql -X -q -v ON_ERROR_STOP=1 -U postgres "$@"; }
as_root() { docker run --pull never --rm -i --user root --network none --volume "$work:/work" --entrypoint sh "$image" -ec "$1"; }

cleanup() {
    status=$?
    trap - EXIT
    if [ "$status" != 0 ] && [ -f "$work/compose.yml" ]; then compose logs --no-color --tail 50 >&2 || true; fi
    if [ -f "$work/compose.yml" ]; then compose down --volumes --timeout 5 >/dev/null 2>&1 || true; fi
    docker rm -f -v "$name-db" >/dev/null 2>&1 || true
    docker network rm "$name" >/dev/null 2>&1 || true
    as_root 'rm -rf /work/* /work/.env' >/dev/null 2>&1 || true
    rm -rf "$work"
    exit "$status"
}
trap cleanup EXIT

# Wait until a command succeeds.
until_ok() {
    for _ in $(seq 60); do
        if "$@" >/dev/null 2>&1; then return 0; fi
        sleep 1
    done
    fail "gave up waiting for: $1 $2"
}

# What is in the image
docker run --pull never --rm -i --network none --entrypoint python "$image" - <<'EOF'
import importlib.util, os, subprocess, tempfile, wave
from pathlib import Path
import numpy as np
from scipy.io import wavfile
import psycopg, psycopg_pool, opentelemetry.sdk, opentelemetry.exporter.otlp.proto.http
assert os.getuid() and os.getgid(), "the image runs as root"
assert importlib.util.find_spec("ensurepip") is None, "the image still includes ensurepip"
os.chdir(tempfile.mkdtemp())
RATE = 16000
tone = 0.5 * np.sin(2 * np.pi * 440 * np.arange(3 * RATE) / RATE)
raw = (tone * 32767).astype("<i2").tobytes()
PCM = ["-ar", str(RATE), "-ac", "1", "-f", "s16le"]
def ffmpeg(*args, data=None):
    done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args], input=data, capture_output=True)
    assert not done.returncode, f"FFmpeg failed: {args} {done.stderr.decode()}"
    return done.stdout
def heard(sound, seconds, what):
    """The length, and that nearly all of the sound is still the tone."""
    x = np.frombuffer(sound, "<i2").astype(float)
    assert abs(len(x) / RATE - seconds) < 0.15, f"{what} lasts {len(x) / RATE} s"
    power = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    near = np.abs(np.fft.rfftfreq(len(x), 1 / RATE) - 440) < 10
    assert power[near].sum() > 0.99 * power.sum(), f"{what} is not the tone"
    return np.sqrt(np.mean(x**2))
# Out and in again, through pipes and through files
for name, codec in (("mp3", "libmp3lame"), ("flac", "flac"), ("wav", "pcm_s16le")):
    piped = ffmpeg(*PCM, "-i", "pipe:0", "-c:a", codec, "-f", name, "pipe:1", data=raw)
    heard(ffmpeg("-f", name, "-i", "pipe:0", *PCM, "pipe:1", data=piped), 3, f"piped {name}")
    ffmpeg(*PCM, "-i", "pipe:0", f"tone.{name}", data=raw)
    heard(ffmpeg("-i", f"tone.{name}", *PCM, "pipe:1"), 3, name)
ffmpeg("-i", "tone.wav", "-c:a", "aac", "-b:a", "32k", "-f", "adts", "tone.aac")
frames = Path("tone.aac").read_bytes()
assert frames[0] == 0xFF and frames[1] & 0xF6 == 0xF0 and len(frames) > 5000, "no AAC frames"
# Every kind of sample in a WAV file
kinds = {"u8": (tone * 127 + 128).astype("u1"), "s32": (tone * 2**31).astype("<i4"), "f32": tone.astype("<f4")}
for name, samples in kinds.items():
    wavfile.write(f"{name}.wav", RATE, samples)
with wave.open("s24.wav", "wb") as out:
    out.setparams((1, 3, RATE, 0, "NONE", ""))
    out.writeframes((tone * 2**31).astype("<i4").view("u1").reshape(-1, 4)[:, 1:].tobytes())
for name in (*kinds, "s24"):
    heard(ffmpeg("-i", f"{name}.wav", *PCM, "pipe:1"), 3, name)
# The filters
plain = heard(raw, 3, "the tone")
half = heard(ffmpeg("-i", "tone.wav", "-af", "volume=0.5", *PCM, "pipe:1"), 3, "volume")
assert abs(half / plain - 0.5) < 0.01, "volume"
loud = heard(ffmpeg("-i", "tone.wav", "-af", "loudnorm=I=-30:TP=-2", *PCM, "pipe:1"), 3, "loudnorm")
assert loud < 0.5 * plain, "loudnorm"
graph = "[0:a]atrim=1:2,asetpts=N/SR/TB[a];[1:a]aresample=8000,aresample=16000[b];[a][b]concat=n=2:v=0:a=1"
heard(ffmpeg("-i", "tone.flac", "-i", "tone.mp3", "-filter_complex", graph, *PCM, "pipe:1"), 4, "trim and concat")
# Nothing that brings another licence or reaches the network
assert b"Lesser General Public" in ffmpeg("-L"), "FFmpeg is not LGPL"
listed = subprocess.run(["ffmpeg", "-hide_banner", "-protocols"], capture_output=True, text=True).stdout
assert {line.strip() for line in listed.splitlines()[1:]} == {"Input:", "Output:", "file", "pipe"}, listed
EOF
docker run --pull never --rm -i --network none --read-only --entrypoint python "$image" - <<'EOF'
import http.server, os, subprocess, threading
seen = set()
class Collector(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        seen.add(self.path)
        self.send_response(200)
        self.end_headers()
    def log_message(self, *_): pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Collector)
threading.Thread(target=server.serve_forever, daemon=True).start()
address = f"http://127.0.0.1:{server.server_port}"
subprocess.run(["airsweeper", "detectors"], check=True, stdout=subprocess.DEVNULL,
    env=os.environ | {"OTEL_EXPORTER_OTLP_ENDPOINT": address})
assert "/v1/traces" in seen, f"telemetry sent {seen}"
EOF
say "driver, telemetry and FFmpeg work, and the image does not run as root"

# A database with invented rows, filled by the image's own command
# Only the database, loader and viewer share this private network.
database_image=$(python3 "$here/src/airsweeper/viewer/database_image.py")
docker network create --internal "$name" >/dev/null
docker run --pull never -d --name "$name-db" --network "$name" --network-alias database \
    -e POSTGRES_PASSWORD="$secret" "$database_image" >/dev/null
until_ok docker exec "$name-db" pg_isready -h 127.0.0.1 -U postgres
sql -c 'CREATE EXTENSION IF NOT EXISTS vector' -c 'CREATE EXTENSION IF NOT EXISTS pg_search' \
    -c 'CREATE EXTENSION IF NOT EXISTS postgis' -c 'CREATE SCHEMA radio' 2>/dev/null
mkdir "$work/config" "$work/copies" "$work/shares" "$work/shares/audio" "$work/shares/older"
docker run --pull never --rm --network none --entrypoint ffmpeg "$image" -v error -f s16le -ar 8000 -ac 1 -i /dev/zero -t 2 \
    -f mp3 pipe:1 >"$work/shares/audio/example.mp3"
cp "$work/shares/audio/example.mp3" "$work/shares/older/example.mp3"
printf 'host=database user=postgres dbname=postgres password=%s' "$secret" >"$work/config/load.dsn"
as_root 'chown -R 10001:10001 /work/config /work/copies; chmod 600 /work/config/load.dsn; chmod 700 /work/copies'
docker run --pull never --rm -i --network "$name" --volume "$work/config:/config" --entrypoint python "$image" - <<'EOF'
import subprocess, tempfile
from pathlib import Path
from airsweeper import listen_store
folder = Path(tempfile.mkdtemp())
row = {"mode": "example", "utc": "2025-01-01T00:00:00Z", "frequency_hz": 100000, "sample_offset": 10}
message = dict(row, passed=True, check="test", decoded={"text": "Invented message"}, decoder_version="test")
call = dict(row, mode="nfm", status="audio", seconds=2)
with listen_store.run(folder / "listen.db", {}) as (db, run):
    listen_store.insert(db, run, folder, [("messages", message), ("calls", call)], {"path": "example", "uid": "example"})
subprocess.run(["airsweeper", "listen", "sync", "--dsn-file", "/config/load.dsn",
    "--database", folder / "listen.db"], check=True, stdout=subprocess.DEVNULL)
EOF
sql -c "UPDATE radio.call SET mp3='/old/audio/example.mp3'"
call=$(sql -At -c 'SELECT event_key FROM radio.event JOIN radio.call ON event_id=id')

# The roles, exactly as the guide makes them
awk '/^```sql$/ {inside = 1; next} /^```$/ {inside = 0} inside' "$here/docs/viewer/deploy.md" | sql >/dev/null
printf "ALTER ROLE viewer_read PASSWORD '%s'; ALTER ROLE viewer_edit PASSWORD '%s';" "$secret" "$secret" | sql

# The example, exactly as the guide installs it, with the media folders missing
cp "$here/docs/viewer/compose.example.yml" "$work/compose.yml"
printf 'networks: {default: {external: true, name: "%s"}}\n' "$name" >"$work/compose.override.yml"
printf 'services:\n  viewer:\n    pull_policy: never\n' >>"$work/compose.override.yml"
printf 'VIEWER_IMAGE=%s\nVIEWER_ADDRESS=127.0.0.1:0\n' "$image" >"$work/.env"
as_root 'cd /work/config; rm load.dsn; cat >viewer.toml; chown 10001:10001 viewer.toml' <<'EOF'
[viewer]
read_dsn_file = "read.dsn"
edit_dsn_file = "edit.dsn"
copies = "/data"
roots.audio = {prefix = "/old/audio", folder = "/media/audio"}
roots.older_audio = {prefix = "/old/first", folder = "/media/older_audio"}
roots.clips = {prefix = "/old/clips", folder = "/media/clips"}
roots.spectrums = {prefix = "/old/spectrums", folder = "/media/spectrums"}
roots.pictures = {prefix = "/old/pictures", folder = "/media/pictures"}
EOF
for role in read edit; do
    printf 'host=database user=viewer_%s dbname=postgres password=%s' "$role" "$secret" |
        as_root "umask 077; cat >/work/config/$role.dsn; chown 10001:10001 /work/config/$role.dsn"
done
# As in the deployment guide, migrate before the first editable viewer or worker starts.
compose run --rm viewer viewer migrate --config /etc/airsweeper/viewer.toml >/dev/null 2>&1 || fail "initial viewer migrate"
if ! compose up --detach --wait --pull never 2>"$work/up.log"; then cat "$work/up.log" >&2; fail "the viewer did not start"; fi

# The internal bridge does not publish host ports. Use the installed
# interpreter inside the viewer so the same HTTP checks still run offline.
get() {
    compose exec -T viewer python - "$@" <<'EOF'
import http.client, sys

path, *options = sys.argv[1:]
client = http.client.HTTPConnection("127.0.0.1", 8090, timeout=15)
if options == ["clean"]:
    client.request("POST", path, b"{}", {"Origin": "http://127.0.0.1:8090", "Content-Type": "application/json"})
else:
    client.request("GET", path)
response = client.getresponse()
if options == ["status"]:
    print(response.status)
else:
    sys.stdout.buffer.write(response.read())
    if options == ["clean"]:
        sys.stdout.buffer.write(f" {response.status}".encode())
EOF
}
status() { get "$1" status; }
answers() { [ "$(status "$1")" = "$2" ]; }
files() { get /api/v1/health | jq -c '.files | map_values(.state)'; }
answers /healthz 200 || fail "/healthz"
until_ok answers /readyz 200
say "/healthz $(get /healthz)"
say "/readyz $(get /readyz)"
missing=$(files | jq -c 'to_entries | map(select(.value == "storage_missing").key) | sort')
[ "$missing" = '["audio","clips","older_audio","pictures","spectrums"]' ] || fail "missing media: $(files)"
[ "$(files | jq -r .copies)" = available ] || fail "copies: $(files)"
heard() { get "/api/v1/items/$call/audio/state" | jq -r ".$1.state"; }
[ "$(heard original)" = storage_missing ] || fail "a call without its folder: $(heard original)"
say "starts without its media folders and calls them storage_missing"

# A share that is there
printf 'VIEWER_AUDIO=%s/shares/audio\nVIEWER_OLDER_AUDIO=%s/shares/older\n' "$work" "$work" >>"$work/.env"
compose up --detach --wait 2>/dev/null
[ "$(files | jq -c '[.audio, .older_audio]')" = '["available","available"]' ] || fail "present media: $(files)"
for place in audio first; do
    sql -c "UPDATE radio.call SET mp3='/old/$place/example.mp3'"
    get "/api/v1/items/$call/audio" | cmp - "$work/shares/audio/example.mp3" || fail "a call in $place does not play"
done
say "plays a call from both audio folders"

# The image has no model, so cleaning is off. It says so, and the rest does not need it.
[ "$(heard original) $(heard cleaned)" = "available cleaning_off" ] || fail "state: $(heard original) $(heard cleaned)"
answer=$(get "/api/v1/items/$call/audio/cleaned" clean)
[ "${answer##* }" = 409 ] && [[ "$answer" = *'"cleaning_off"'*"Cleaning is not set up on this viewer."* ]] || fail "cleaning: $answer"
answers /readyz 200 || fail "/readyz without a cleaner"
answers "/api/v1/items/$call/audio" 200 || fail "audio without a cleaner"
say "says that cleaning is off, and works without it"

# One writable folder on disk and one in memory, and no more rights than an ordinary user
compose exec -T viewer python - <<'EOF'
import os, tempfile
from pathlib import Path
def writable(folder):
    try:
        (Path(folder) / "probe").touch()
        (Path(folder) / "probe").unlink()
    except OSError:
        return False
    return True
assert os.getuid() == 10001
places = ["/", "/tmp", "/opt/airsweeper", "/etc/airsweeper", "/data",
    *(f"/media/{name}" for name in ("audio", "older_audio", "clips", "spectrums", "pictures"))]
assert [place for place in places if writable(place)] == ["/tmp", "/data"]
with tempfile.TemporaryDirectory() as scratch:  # as large as the largest call that is cleaned
    assert Path(scratch, "original.mp3").write_bytes(bytes(64 << 20)) == 64 << 20
for line in Path("/proc/self/mountinfo").read_text().splitlines():
    fields = line.split()
    if fields[4] == "/tmp":
        assert fields[fields.index("-") + 1] == "tmpfs", "/tmp is on disk"
    if not fields[4].startswith(("/proc", "/sys", "/dev")) and fields[5].split(",")[0] == "rw":
        assert fields[4] in ("/data", "/tmp", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf"), fields[4]
status = dict(line.split(":\t") for line in Path("/proc/self/status").read_text().splitlines() if ":\t" in line)
assert int(status["CapBnd"], 16) == 0 and status["NoNewPrivs"] == "1"
EOF
say "only the copies folder and a temporary folder in memory are writable"

# The rights of the roles
may() { docker exec -e PGPASSWORD="$secret" "$name-db" psql -X -q -h 127.0.0.1 -U "$1" -d postgres -v ON_ERROR_STOP=1 -c "$2" >/dev/null 2>&1; }
for role in viewer_read viewer_edit; do
    may "$role" 'SELECT * FROM radio.event' || fail "$role cannot read"
    if may "$role" 'DELETE FROM radio.event'; then fail "$role can change the search copy"; fi
    if may "$role" 'CREATE TABLE radio.extra()'; then fail "$role can add to the search copy"; fi
done
may viewer_edit 'CREATE TABLE viewer.example(a int); INSERT INTO viewer.example VALUES(1)' || fail "viewer_edit cannot write"
may viewer_read 'SELECT * FROM viewer.example' || fail "viewer_read cannot read edits"
if may viewer_read 'DELETE FROM viewer.example'; then fail "viewer_read can change edits"; fi
say "each role has only its own rights"

# A job goes on when the container is stopped or killed in the middle. It ends only when told to.
cat >"$work/invented.py" <<'EOF'
import asyncio
from airsweeper.viewer import jobs
@jobs.handler("invented")
async def step(conn, job):
    await asyncio.sleep(0.2)
    job.progress += 1
    return "end" in job.spec
EOF
package=$(docker run --pull never --rm --network none --entrypoint python "$image" -c 'import airsweeper.viewer as v; print(v.__path__[0])')
printf '    volumes: ["%s:%s/invented.py:ro"]\n' "$work/invented.py" "$package" >>"$work/compose.override.yml"
compose run --rm viewer viewer migrate --config /etc/airsweeper/viewer.toml >/dev/null 2>&1 || fail "viewer migrate"
compose up --detach --wait 2>/dev/null
sql -c "INSERT INTO viewer.job(kind,spec) VALUES('invented','{}')"
job() { sql -At -F ' ' -c "SELECT state,progress FROM viewer.job WHERE kind='invented'"; }
beyond() { [ "$(job | cut -d ' ' -f 2)" -gt "$1" ]; }
until_ok beyond 5
compose restart viewer 2>/dev/null
stopped=$(job)
until_ok beyond "${stopped#* }"
compose kill viewer 2>/dev/null
killed=$(job)
compose up --detach --wait 2>/dev/null
until_ok beyond "${killed#* }"
sql -c "UPDATE viewer.job SET spec='{\"end\": true}' WHERE kind='invented'"
ended() { [[ "$(job)" = done* ]]; }
until_ok ended
say "a job goes on after a stop ($stopped) and a kill ($killed), and ends ($(job))"

# The database goes away, and then the container starts again without it
docker stop "$name-db" >/dev/null
answers /healthz 200 || fail "/healthz needs the database"
answers /readyz 503 || fail "/readyz without a database"
compose restart viewer 2>/dev/null
until_ok answers /healthz 200
answers /readyz 503 || fail "/readyz after a restart without a database"
docker start "$name-db" >/dev/null
until_ok answers /readyz 200
say "outlives the database"

# The password is only in its file
container=$(compose ps --quiet viewer)
{
    docker inspect "$container"
    docker logs "$container" 2>&1
    docker top "$container"
    docker image inspect "$image"
    docker history --no-trunc "$image"
    compose exec -T viewer sh -c 'cat /proc/[0-9]*/cmdline /proc/[0-9]*/environ 2>/dev/null | tr "\000" "\n"'
} >"$work/public.txt"
if grep -q -e "$secret" -e host=database -e viewer_read "$work/public.txt"; then fail "connection details leaked"; fi
say "connection details stay in their files"
say "passed"

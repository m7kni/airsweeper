# Run the published airsweeper images

Start with invented recordings on one Linux machine. This example runs a pinned ParadeDB database, a loader and the viewer. The viewer starts its own background worker when you give it the edit connection file. It does not need a radio. [Meaning search](#add-meaning-search) and [Intel speech](#add-intel-speech) are opt-in. By default the example follows the published `:main` image on **manual** updates, not on every merge.

This is a fresh search copy, not an in-place upgrade or a replacement for a live system. The loader here copies one local SQLite results store. It does not watch for finished SigMF recordings or load a shared harvest. For that layout use [the shared harvest example](../../docs/shared-harvest.md). Do not run both loaders on the same `radio` schema.

## Prepare a private project

Use Bash, Docker with Compose 2.24.4 or later, `openssl` and `curl`. Run as a non-root user with access to Docker. Use a private checkout on a local filesystem; keep the relative paths to the viewer Compose example and the cluster fixture. From a fresh checkout:

```sh
cd deploy/upstream
umask 077
mkdir -p config/{postgres,viewer,loader,maintenance} state/{postgres,results} \
    media/{audio,older_audio,clips,spectrums,pictures} recordings copies decoders
openssl rand -hex 32 > config/postgres/password
printf 'VIEWER_IMAGE=ghcr.io/m7kni/airsweeper:main\nVIEWER_USER=%s:%s\n' "$(id -u)" "$(id -g)" > .env
printf 'VIEWER_%s=%s\n' AUDIO "$PWD/media/audio" OLDER_AUDIO "$PWD/media/older_audio" \
    CLIPS "$PWD/media/clips" SPECTRUMS "$PWD/media/spectrums" PICTURES "$PWD/media/pictures" \
    COPIES "$PWD/copies" >> .env
```

Do not regenerate the PostgreSQL password file on an existing database. The absolute paths in `.env` are needed because the viewer service inherits its mounts from another file. Start Compose from this folder each time. On Linux, the numeric user in `.env` must match the owner inside the containers; adapt it if your engine remaps user IDs.

```sh
docker compose --profile '*' config --quiet
docker compose pull db viewer
docker compose up -d --wait db
```

The database listens on the project network and on host loopback for backup. Do not publish this example's database port on another interface. PostgreSQL trusts its local socket **inside the database container** for bootstrap. Do not mount that socket elsewhere or give untrusted users access to Docker. Database clients on TCP use password authentication.

## Set up the logins

[`init.sql`](init.sql) runs only on the first start of an empty database folder. It creates the logins with no passwords, so they cannot yet connect over TCP. Use an administrator inside the container to set a different, randomly generated password for each login below. Leave the optional logins unset until you need them. Store the passwords in a password manager. Type them at the prompts, not as SQL literals or Docker arguments.

```sh
docker compose exec db psql -X -U postgres -d search
```

```text
\password radio_loader
\password viewer_read
\password viewer_edit
\password radio_maintenance
\password radio_backup
\quit
```

Create the following files with an editor under the same `umask 077`. Each takes one libpq line of the form `host=db dbname=search user=viewer_read password=<its password>`. Use the corresponding `user` in each file. Set mode `0600` and keep each file owned by the account that reads it. Neither the reader nor the loader is a database administrator.

| File | Login | Purpose |
| --- | --- | --- |
| `config/loader/loader.dsn` | `radio_loader` | Owns `radio` and `control`. The loader creates and changes its own tables |
| `config/viewer/read.dsn` | `viewer_read` | Reads the search copy and viewer tables. Cannot write |
| `config/viewer/edit.dsn` | `viewer_edit` | Owns `viewer` and `viewer_derived`, including the worker's tables. Reads the search copy, but cannot change it |
| `config/maintenance/maintenance.dsn` | `radio_maintenance` | Inherits the loader's ownership rights to build indexes. Can analyse derived tables, but cannot edit them |

The backup login reads the application tables and sequences, including objects the loader and viewer create later. It has no write or ownership rights. The viewer sees neither the loader, maintenance nor backup connection file. The recorder needs no database login.

Write `config/viewer/viewer.toml`:

```toml
[viewer]
read_dsn_file = "read.dsn"
edit_dsn_file = "edit.dsn"
copies = "/data"
```

## Load the invented recordings

The first command uses the fixture from the shared harvest example. It refuses to write into a non-empty recordings folder. The second command reads the invented paging signals into SQLite. No hardware or outside model is used. Run the loader once before starting the viewer; the loader, not the viewer, prepares `radio` and `control`.

```sh
docker compose run --rm -T invent
docker compose run --rm -T read-recordings
docker compose run --rm -T loader listen sync --dsn-file /run/secrets/loader.dsn --database /results/listen.db
docker compose run --rm -T viewer viewer migrate --config /etc/airsweeper/viewer.toml
docker compose run --rm -T maintain
docker compose up -d --wait viewer loader
curl -fsS http://127.0.0.1:8090/readyz
curl -fsS 'http://127.0.0.1:8090/api/v1/recordings?limit=2'
```

Open [Recordings](http://127.0.0.1:8090/#/recordings). Look for two recordings, then check [Messages](http://127.0.0.1:8090/#/messages?type=pocsag) for paging rows. The viewer is not authenticated and only binds to host loopback. Read [Share the viewer](../../docs/viewer/deploy.md#share-the-viewer) before opening it to anyone else. Liveness does not prove that loading worked. Check the API, the worker's progress and the loader logs after each update.

After the trial, `docker compose --profile '*' down` stops the example without removing its bind-mounted files. Do not reuse the trial's database and source paths for real data. For your own authorised recordings, first prepare a [local results store](../../docs/operations.md#check-known-channels). Keep its path at `/results/listen.db` in the loader. The loader opens the SQLite database read-only; its local mount allows SQLite to create shared-memory sidecars. Do not run an open SQLite store over a file share. If the reader and loader are on different machines, transfer a consistent snapshot, not a live SQLite file without its committed WAL. Do not give the loader a partial snapshot: rows missing from a complete pass can be removed from the search copy.

## Place services on other machines

- **Viewer:** use a private checkout and set up only the viewer's files on that host. Run only `docker compose up -d --wait viewer`; there is no database startup dependency in the viewer service. Edit both viewer connection files to use the database's private DNS name and TCP port. For a routed connection, use `sslmode=verify-full` and put the trusted CA file in `config/viewer/`, referenced by a container path such as `/etc/airsweeper/database-ca.pem`. Configure TLS and restrict `pg_hba.conf` and the firewall to the client hosts on the database side before exposing a listener. The loopback example does not set up TLS. Use the [media mappings](../../docs/viewer/files.md) to preserve the paths in PostgreSQL while mounting the shares read-only. Start only one viewer with the edit file unless you have checked that your version supports the worker layout you want.
- **Recorder:** the separate Compose project below uses the same published image and needs no database login or inbound port.
- **Loader and meaning search:** use their own connection files on the hosts that run them. Change `host`, `port` and TLS settings as for the viewer. If you need a CA file, mount it read-only on the client that uses it and set `sslrootcert` to its path inside that container. Keep the SQLite store local to the loader. The embedding sender does not need a copy of that store.

## Add extra decoders

Use an image that supports `decoder-programs list`. Leave `decoders/` empty when you use only the built-in readers. Otherwise put trusted Linux builds for the container's processor in that private folder. Use the exact program name as the filename, or use `<program>/bin/<program>` for a distribution with its own libraries. The viewer's re-decode jobs and the `read-recordings` service see the folder at `/decoders`, read-only. The loader, recorder, embedding and speech services do not mount it. The folder is not a source of recordings or a replacement for [media mappings](../../docs/viewer/files.md).

```sh
docker compose run --rm -T read-recordings decoder-programs list
```

Check the reported reader, source, extra state and action before trying an invented recording in the relevant mode. A ready `rtl_433` in the folder takes priority over the image's copy. For other programs, an installed copy takes precedence unless you set the preference variable shown by the inventory in that reader service's Compose environment. If you are using the shared harvest instead, configure its reader separately. Read-only mounts protect the files on disk, not the service from a program you choose to run. Keep those programs and any version receipts out of Git.

## Add meaning search

Exact and fuzzy search work without this profile. The optional `embedding` service uses the same published image as the viewer. It mounts only its login and the viewer's meaning search settings, both read-only. It does not serve a model. Use an approved OpenAI-compatible gateway reachable from both containers. Loopback in a container means that container, not the Docker host. For a zero-price local gateway, use a reachable private numeric address and the [local settings](../../docs/viewer/search-coverage.md#set-up-meaning-search). Check that the gateway does not relay text. A paid setup also needs an offline tokenizer cache for both services; the base image's Python package is not the cache.

Put the settings at `config/viewer/embedding.json` with `"viewer": true`. This makes the sender use the viewer's shared permission rather than the standalone command's rules. Set mode `0600`. Stop any existing embedding sender before preparing tables. The following uses the loader login only for the one-off schema preparation; the running sender never receives it.

```sh
mkdir -p -m 700 config/embedding
docker compose run --rm -T -v "$PWD/config/viewer/embedding.json:/run/secrets/embedding.json:ro" \
    loader listen embed --dsn-file /run/secrets/loader.dsn --settings /run/secrets/embedding.json --prepare
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d search < meaning.sql
docker compose exec db psql -X -U postgres -d search -c '\password radio_embedding'
```

Create `config/embedding/embedding.dsn` at mode `0600` using `user=radio_embedding`. The [grants](meaning.sql) let that login read eligible sources and record vectors and reservations. Only the viewer edit login can change permission to send. For an external database, create the same dedicated logins there and apply the grants as its administrator. Use the actual database name in the `CONNECT` grant.

Set `embedding_file = "embedding.json"` in `config/viewer/viewer.toml`, then run the viewer migration and restart the viewer. Follow [Choose what to send](../../docs/viewer/search-coverage.md#choose-what-to-send) to opt in and select the sources and allowance. Saving the settings sends nothing. The service defaults to estimates, with no sends even when the allowance is on:

```sh
docker compose --profile meaning up -d embedding
docker compose --profile meaning logs --tail 20 embedding
```

Check the `distinct`, `tokens` and `written` counts. A missing or disabled permission makes the estimate refuse; check the shared setting and that both services read the same file. To allow unattended sending only after checking the estimate, set `EMBEDDING_EXECUTE=--execute` in `.env` and recreate `embedding`. To stop sends, turn off meaning search in the viewer and remove that setting before recreating the sender. An already reserved request can finish. Recreate the sender if you replace the mounted settings file. Do not enable sending during an invented-data smoke check.

## Add Intel speech

Use the [Intel speech setup](../../docs/listen.md#run-the-intel-job-in-docker) for the supported GPU, licences and model preparation. This overlay runs a published `:speech` image once that tag is available. It needs a matching prepared model directory with its `models.json` receipt. Preparing the models is a separate step, not something the service does on start. The overlay uses the shipped service rather than copying its device, mounts or resource limits. For NVIDIA alone or both cards together, use the [NVIDIA and mixed-worker setup](../../docs/listen.md#run-the-nvidia-job-in-docker) instead of this Intel-only overlay.

This overlay joins the worker and the local database on a second, internal network. It does not give speech access to an external database. If the viewer is on another machine, run the overlay on the database host with the audio available there. Stop any previous transcript writer and finish the initial load and viewer migration before applying its grants:

```sh
mkdir -p -m 700 config/speech
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d search < speech.sql
docker compose exec db psql -X -U postgres -d search -c '\password radio_speech'
```

Create `config/speech/speech.dsn` at mode `0600` using `host=speech-postgres` and `user=radio_speech`. The [grants](speech.sql) allow reading calls, writing transcripts and updating their searchable documents through the database trigger. The login does not own schemas and cannot change calls, embedding settings or viewer edits. Its document delete right is table-wide because the trigger uses the caller's rights. Keep the login private and do not reuse it for another job.

Run this from `deploy/upstream`. Replace the model path and render node with your own. Use the audio folders you mount in the viewer and set the prefixes to the corresponding absolute paths **as stored in PostgreSQL**, not the container mount paths. If only one is used, keep an empty readable directory and an unused prefix for the other.

```sh
export SPEECH_UID=$(id -u) SPEECH_GID=$(id -g)
export SPEECH_DSN="$PWD/config/speech/speech.dsn"
export SPEECH_MODELS=/path/to/prepared/intel
export SPEECH_AUDIO="$PWD/media/audio" SPEECH_OLDER_AUDIO="$PWD/media/older_audio"
export SPEECH_PREFIX=/stored/current SPEECH_OLDER_PREFIX=/stored/older
export SPEECH_RENDER=/dev/dri/renderD128
export SPEECH_RENDER_GID=$(stat -c %g "$SPEECH_RENDER")
speech() { docker compose -f compose.yml -f speech.compose.yml "$@"; }
speech --profile '*' config --quiet
speech pull speech-intel
speech up -d --wait db
speech run --rm -T speech-intel --status
speech up -d speech-intel
speech --profile speech logs --tail 20 speech-intel
```

The database container is recreated when first adding the network, using its existing data directory. Do this in a maintenance window. Check the queue's `done`, `waiting` and `failed` counts, not only the container state. The status command reads the queue but does not test the GPU or prove that a reading can be written. A new copy with no stored voice audio has nothing to transcribe. Use the same overlay arguments for future operations, including `speech --profile '*' down` to stop the project. If you use a local override, include it last with `-f` in the function. Keep the speech settings in your private `.env` if you need them again after logging out.

## Run a separate recorder

On the recorder host, use a fresh private directory with [`recorder.compose.yml`](recorder.compose.yml). It needs an image that includes `airsweeper.continuous`. Use the same published reference as the viewer project. Try one invented pass before mapping any hardware or mounting your recording share:

```sh
umask 077
mkdir -p state/recorder recordings
printf 'VIEWER_IMAGE=ghcr.io/m7kni/airsweeper:main\nVIEWER_USER=%s:%s\n' "$(id -u)" "$(id -g)" > .env
printf 'RECORDER_HZ=100000000\nRECORDER_SECONDS=0.5\n' >> .env
printf '%s\n' '[storage]' 'reserve_gb = 0.0' '[[radio]]' 'label = "example"' \
    'driver = "synthetic"' 'rate_hz = 8000' 'gain = 0' > state/recorder/config.toml
docker compose -f recorder.compose.yml run --rm -T recorder \
    --data /data --destination /handoff --watch 100000000 0.5 --passes 1
```

Look for one `.sigmf-meta` and its `.sigmf-data.zst` partner in `recordings/`. The recorder publishes samples before metadata and retains an undelivered recording locally. Keep the spool and its receipts together. See [continuous recording](../../docs/telemetry.md#check-continuous-recording) for disk limits, backlog and retry commands. Keep the local spool separate from the destination. If the destination is a mounted share, confirm the intended filesystem is mounted at `recordings/` before starting; an ordinary directory there would accept recordings on the wrong disk. The destination must support hard links and directory sync.

For an authorised Airspy, use a separate spool and destination and follow the [radio setup checks](../../docs/getting-started.md#set-up-for-a-radio). The continuous command currently accepts only Airspy or a synthetic radio. Set `driver = "airspy"` and `bias_t = false` explicitly. Choose a numeric gain and supported sample rate. Set a free-space reserve for both storage roots. Set `RECORDER_HZ` and `RECORDER_SECONDS` to the authorised centre and dwell. To select one USB device, put the following in `recorder.local.yml` and set `RECORDER_DEVICE` in `.env` to its current USB device node. Give the container's numeric user permission on the host device; do not use privileged mode. If Linux assigns a new node after reconnect, update `.env` and recreate the container.

```yaml
services:
  recorder:
    devices:
      - "${RECORDER_DEVICE:?set RECORDER_DEVICE in .env}:${RECORDER_DEVICE:?set RECORDER_DEVICE in .env}:rw"
```

Run `docker compose -f recorder.compose.yml -f recorder.local.yml up -d recorder` to repeat the configured dwell until stopped. Check for complete pairs and a draining backlog, not just a running container. Use the destination as a read-only input to the [finished-recording ingest service](../../docs/ingest.md) **in a separate shared harvest deployment**. The SQLite loader in this example does not run readers, read SigMF pairs or consume the shared harvest queue.

## Maintain and back up

The database tuning in [`compose.yml`](compose.yml) is a starting point for a small single host. Leave memory for the viewer, the OS cache and the loader. `shared_buffers` reserves database memory; `effective_cache_size` is a planning estimate, not a reservation. `work_mem` is per operation, not per connection. Concurrent queries, parallel workers, index builds and autovacuum can multiply memory use. The container also limits shared memory used by parallel work. Size the connection limit for all pools, the loader, maintenance, backups and administrator headroom rather than raising it after each error.

The WAL sizes guide checkpoint frequency. `max_wal_size` is a soft target: long transactions, busy writers and replication can leave more WAL on disk. Allow for peaks and watch free space. The example does not turn off durable writes. The image digest pins PostgreSQL and its extensions; update those [separately](../../docs/viewer/deploy.md#update-the-database-image).

Install the [maintenance service](airsweeper-maintain.service) and [timer](airsweeper-maintain.timer) in the project owner's `~/.config/systemd/user/`. Set `WorkingDirectory` to the absolute project path and check the Docker executable in `ExecStart`. Run these as the same user who started the Compose project:

```sh
systemd-analyze --user verify ~/.config/systemd/user/airsweeper-maintain.{service,timer}
systemctl --user daemon-reload
systemctl --user start airsweeper-maintain.service
systemctl --user enable --now airsweeper-maintain.timer
```

The timer runs weekly and catches up after downtime when the user manager starts. If it must run without a login, arrange for the user manager to run at boot. After bulk loads, start the same service manually so systemd does not start a second run while it is active. Check failed runs in `journalctl --user -u airsweeper-maintain.service`. After an interrupted run, check `docker compose ps -a` for a maintenance container before retrying.

For daily full backups reuse the [shipped backup service and timer](../../docs/viewer/deploy.md#schedule-a-full-database-backup). The airsweeper image does not ship `pg_dump` or `pg_restore`, so run the shipped backup command on the database host with PostgreSQL 18 client tools. Install it with `uv sync --locked --no-dev` in a checkout outside home directories, which the backup unit cannot read. Set the service's `ExecStart` to use that checkout's `.venv/bin/python` instead of `/usr/bin/env python3`.

In the backup account's private `/etc/airsweeper/backup.pgservice`, use `[airsweeper-backup]` with `host=127.0.0.1`, `port=55432`, `dbname=search` and `user=radio_backup`, and that login's password. Use `POSTGRES_PORT` instead if you changed it. Follow the linked guide to start the service, rehearse a restore into a separate database, then enable `airsweeper-db-backup.timer`. In the rehearsal, create the target database with `createdb --template=template0` so ParadeDB's default template does not pre-create schemas that the archive restores. The backup service writes to `/var/lib/airsweeper-db-backup` by default. A full dump covers the database, not the cluster roles or files on disk.

Keep these outside the containers:

| Keep | Why |
| --- | --- |
| Compose files, `.env`, bootstrap and optional grant SQL, `config/`, any overrides, timer and backup connection settings | Recreate the services, logins and grants. Protect the connection files and keys |
| `state/postgres/` and verified dumps, including hidden retention state | Keep the active database and separate backups. Do not copy a running data directory as a backup |
| `recordings/`, recorder configuration, data and any handoff spool | Preserve original samples, SigMF sidecars and unsent work |
| `state/results/` and any other source stores, plans and sealed results | Preserve loader inputs and their stable paths. Use a consistent SQLite backup or stop its writer before copying |
| `media/` and any mounted media roots | Preserve the files behind the search links, including audio, clips, pictures and spectra |
| `copies/`, `decoders/`, speech models and receipts, and any configured tokenizer cache | Keep wanted exports, optional programs and the offline files needed by the chosen image. Keep model, image and settings versions together |

Test that a restored viewer can open a recording and play a known file, not just that `/readyz` succeeds.

## Choose when to update

The example does not run Watchtower, and its application labels default to `false`. Keep `VIEWER_IMAGE` on a known tag or `ghcr.io/m7kni/airsweeper@sha256:<digest>` to pin the exact image. Use the same reference on the recorder. Take a backup, stop writers and the viewer, check the release notes, then follow the [ordered upgrade](../../docs/viewer/deploy.md#upgrade). Pull explicitly, using the same image for the loader, the viewer and their one-off commands. Run the loader, the viewer migration and maintenance before restarting. Reapply the optional grants if the upgrade replaces a table or view they cover. Check the loaded recording count and that the worker catches up. Pin `SPEECH_IMAGE` separately and keep the matching model directory. A restart on an older image is not a database rollback.

The labels do not enable database upgrades. Check the [limits of the viewer's startup upgrade](../../docs/viewer/deploy.md#apply-the-last-load-change-at-viewer-start) for your release. Only opt in after proving mixed-version startup and recovery for every service on a disposable copy. Run any existing Watchtower in label-enabled mode (`--label-enable`); never run an unfiltered watcher against this project. Set `AIRSWEEPER_WATCHTOWER_ENABLE=true` in the search host's `.env` and recreate the viewer, loader and embedding sender if used to apply their new labels. Speech and the recorder have separate opt-ins, `SPEECH_WATCHTOWER_ENABLE=true` and `RECORDER_WATCHTOWER_ENABLE=true`. The database, scheduled maintenance and backups are not labelled for updates. Do not point an automatic watcher at an active shared harvest ingest: it must finish its batch before a version change.

To stop automatic updates, stop or exclude the containers in the watcher first. Set the flags to `false` or remove them, choose your pinned image, then recreate the affected containers in your maintenance window. Changing `.env` alone does not relabel a running container.

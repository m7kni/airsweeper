# Run the published airsweeper images

Start with invented recordings on one Linux machine. This example runs a pinned ParadeDB database, a loader and the viewer. The viewer starts its own background worker when you give it the edit connection file. It does not need a radio. By default the example follows the published `:main` image on **manual** updates, not on every merge.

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

[`init.sql`](init.sql) runs only on the first start of an empty database folder. It creates the logins with no passwords, so they cannot yet connect over TCP. Use an administrator inside the container to set a different, randomly generated password for each login. Store them in a password manager. Type them at the prompts, not as SQL literals or Docker arguments.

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
- **Decoders:** `decoders/` is reserved and mounted read-only in services that read samples. An empty folder is fine. Do not put binaries in this checkout or assume a release discovers external decoders until that release documents the interface.
- **Optional speech and meaning search:** neither runs by default. Add the published speech service from `deploy/speech/compose.yml` when it is available, with its own connection file and read-only audio mounts. For meaning search, follow [the separate setup](../../docs/viewer/search-coverage.md#set-up-meaning-search) to prepare the tables as the loader and grant the additional rights explicitly. Use an approved endpoint and opt in to sending text. Do not share the loader login with the viewer or turn a test into a paid or external request.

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
| Compose files, `.env`, `init.sql`, `config/`, any overrides, timer and backup connection settings | Recreate the services, logins and grants. Protect the connection files and keys |
| `state/postgres/` and verified dumps, including hidden retention state | Keep the active database and separate backups. Do not copy a running data directory as a backup |
| `recordings/`, recorder configuration, data and any handoff spool | Preserve original samples, SigMF sidecars and unsent work |
| `state/results/` and any other source stores, plans and sealed results | Preserve loader inputs and their stable paths. Use a consistent SQLite backup or stop its writer before copying |
| `media/` and any mounted media roots | Preserve the files behind the search links, including audio, clips, pictures and spectra |
| `copies/`, `decoders/` and any model folders you supply | Keep wanted exports, optional programs and the offline models they need |

Test that a restored viewer can open a recording and play a known file, not just that `/readyz` succeeds.

## Choose when to update

The example does not run Watchtower, and its application labels default to `false`. Keep `VIEWER_IMAGE` on a known tag or `ghcr.io/m7kni/airsweeper@sha256:<digest>` to pin the exact image. Use the same reference on the recorder. Take a backup, stop writers and the viewer, check the release notes, then follow the [ordered upgrade](../../docs/viewer/deploy.md#upgrade). Pull explicitly, using the same image for the loader, the viewer and their one-off commands. Run the loader, the viewer migration and maintenance before restarting. Check the loaded recording count and that the worker catches up. A restart on an older image is not a database rollback.

The labels do not enable database upgrades. Check the [limits of the viewer's startup upgrade](../../docs/viewer/deploy.md#apply-the-last-load-change-at-viewer-start) for your release. Only opt in after proving mixed-version startup and recovery for every service on a disposable copy. Run any existing Watchtower in label-enabled mode (`--label-enable`); never run an unfiltered watcher against this project. Set `AIRSWEEPER_WATCHTOWER_ENABLE=true` in the search host's `.env` and recreate the viewer and loader to apply their new labels. On the recorder host, `RECORDER_WATCHTOWER_ENABLE=true` is a separate opt-in. The database, scheduled maintenance and backups are not labelled for updates. Do not point an automatic watcher at an active shared harvest ingest: it must finish its batch before a version change.

To stop automatic updates, stop or exclude the containers in the watcher first. Set the flags to `false` or remove them, choose your pinned image, then recreate the affected containers in your maintenance window. Changing `.env` alone does not relabel a running container.

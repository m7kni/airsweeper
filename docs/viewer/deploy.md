---
description: Run the airsweeper viewer as one container beside its database, then upgrade it, roll it back, back it up or move it to another machine.
kind: guide
reader: operator
---

# Deploy the viewer

This page runs the viewer in one container. The container needs a database, a few folders and no radio. It keeps nothing of its own, so you can move it to any machine that reaches the database and the file share. To run the viewer without Docker, see [Set up the viewer](setup.md).

## Before you start

- Docker with Compose 2.24 or later.
- A PostgreSQL [search copy](../listen.md#search-a-private-copy), filled at least once.
- The media folders mounted on this machine, if you have them.

Names such as `search`, `radio_loader` and `database.example` on this page are placeholders. Use your own.

!!! warning "Access is unrestricted by default"
    Without `[viewer.auth]`, anyone who can reach the port can use all enabled features. The example makes the viewer visible on this computer only. [Set up sharing](#share-the-viewer) before opening it to others.

## Create the database roles

The viewer uses two roles. `viewer_read` can only read. `viewer_edit` can also write to the schemas `viewer` and `viewer_derived`, and nowhere else by default. [Meaning search](search-coverage.md) needs extra grants only when you opt in.

Run this once in the search database, as an administrator. After `FOR ROLE`, replace `postgres` with the role that loads the search copy, such as `radio_loader`. Otherwise the viewer cannot read tables that a later release adds.

```sql
CREATE ROLE viewer_read LOGIN;
CREATE ROLE viewer_edit LOGIN;

GRANT USAGE ON SCHEMA radio TO viewer_read, viewer_edit;
GRANT SELECT ON ALL TABLES IN SCHEMA radio TO viewer_read, viewer_edit;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA radio
    GRANT SELECT ON TABLES TO viewer_read, viewer_edit;

CREATE SCHEMA viewer AUTHORIZATION viewer_edit;
CREATE SCHEMA viewer_derived AUTHORIZATION viewer_edit;
GRANT USAGE ON SCHEMA viewer, viewer_derived TO viewer_read;
ALTER DEFAULT PRIVILEGES FOR ROLE viewer_edit IN SCHEMA viewer, viewer_derived
    GRANT SELECT ON TABLES TO viewer_read;
```

Then set a password for each role with `\password viewer_read` and `\password viewer_edit` in `psql`. It asks for the password, so none ends up in a command or in the database log.

If you drop the `radio` schema to rebuild the search copy, its grants go with it. Repeat the three statements about `radio` afterwards.

## Install

1. Make a folder, and put the [example](https://github.com/m7kni/airsweeper/blob/main/docs/viewer/compose.example.yml) in it as `compose.yml`.

    ```sh
    mkdir -p viewer/config viewer/copies
    cd viewer
    curl -fsSo compose.yml https://raw.githubusercontent.com/m7kni/airsweeper/main/docs/viewer/compose.example.yml
    ```

2. Write `.env` beside it. [Choose the image](../getting-started.md#choose-the-image) for the viewer and the maintenance commands below. Name one release, not `latest`, so that you decide when to upgrade.

    ```sh
    VIEWER_IMAGE=ghcr.io/rknightion/airsweeper:<version>
    VIEWER_AUDIO=/mnt/share/audio
    ```

3. Write `config/viewer.toml`. The folders are those inside the container, so they stay the same on every machine. Each `prefix` is how those paths start in the database. Leave out the media that you do not have.

    ```toml
    [viewer]
    read_dsn_file = "read.dsn"
    edit_dsn_file = "edit.dsn"
    copies = "/data"

    [viewer.roots.audio]
    prefix = "/old/audio"
    folder = "/media/audio"
    ```

    If calls were also stored in a second place, set `VIEWER_OLDER_AUDIO` in `.env` and add `[viewer.roots.older_audio]` with the folder `/media/older_audio`. [Give the viewer its files](files.md) explains the prefixes.

4. Write one connection string to `config/read.dsn` and one to `config/edit.dsn`. Use an editor, so that the password does not stay in your shell history.

    ```text
    host=database.example dbname=search user=viewer_read password=<password>
    ```

5. Give the files to the user of the container. The viewer refuses a connection file that anyone else can read.

    ```sh
    sudo chown -R 10001:10001 config copies
    sudo chmod 600 config/read.dsn config/edit.dsn
    sudo chmod 700 copies
    ```

    To keep the copies in another folder, set `VIEWER_COPIES` in `.env`. Create that folder, and give it the same owner and mode.

6. Create the viewer's own tables. You can run this again at any time: it adds only what is missing.

    ```sh
    docker compose run --rm viewer viewer migrate --config /etc/airsweeper/viewer.toml
    ```

7. Start it.

    ```sh
    docker compose up --detach --wait
    ```

### Settings of the example

The example limits the viewer container to 4 GiB of memory, including its temporary files.
Compose checks the viewer at `/healthz`. The image has no general HTTP check because a radio
or a command line task need not run a web server.

Each JSON write to the viewer can carry up to 2 MiB. The viewer replies with HTTP 413 if the body is larger.

| Variable in `.env` | Default | Meaning |
| --- | --- | --- |
| `VIEWER_IMAGE` | required | Image and release |
| `VIEWER_USER` | `10001:10001` | User and group that own the connection files and can read the media. Never use `0` |
| `VIEWER_ADDRESS` | `127.0.0.1:8090` | Address and port on this machine |
| `VIEWER_AUDIO`, `VIEWER_OLDER_AUDIO`, `VIEWER_CLIPS`, `VIEWER_SPECTRUMS`, `VIEWER_PICTURES` | a folder in `media/` | Media folders, mounted read-only |
| `VIEWER_COPIES` | `copies/` | Cleaned copies and exports, the only folder on disk the container can write to. It must be outside the media folders |

If the browser uses a name or IP address other than `localhost` or a loopback address, add it to `hosts` under `[viewer]` in `viewer.toml`. See [Settings](../configuration.md). To export telemetry, put `OTEL_EXPORTER_OTLP_ENDPOINT` in `telemetry.env`. See [Telemetry](../telemetry.md).

### Reach a database in another container

Inside the viewer's container, `localhost` is the container itself. If the database runs in Docker on the same machine, join its network with a `compose.override.yml`, and use the name of the database's container as `host`:

```yaml
networks:
  default:
    external: true
    name: <database-network>
```

## Share the viewer

Keep the port private and use HTTPS for remote access. Choose **one** of the following tables in `viewer.toml`, then restart the viewer. A `reader` can browse the whole search copy and play stored audio. Share only with people you trust with all of it. An `owner` can also write, use live radio and run meaning queries, subject to the features you enabled. You can keep `edit_dsn_file` for the worker even when everyone using the page is a reader.

For a browser, put an authenticating proxy in front of the viewer. Allow only that proxy to connect, preserve the original `Host` and replace the identity header on every request with the authenticated name. Never pass through a visitor's value. Set `trusted_proxy` to the smallest network containing your proxy, using the address the viewer sees on the socket, not a forwarded address. The example assumes a proxy on loopback and no untrusted local users.

```toml
[viewer.auth]
mode = "proxy"
trusted_proxy = "127.0.0.1/32"
identity_header = "X-Viewer-User"

[viewer.auth.identities]
operator = "owner"
guest = "reader"
```

For apps, use static tokens instead. Create a separate private file beside the settings file for each role you need. Use a random value such as 32 random bytes encoded as hex, on one line. The viewer accepts at least 32 letters, digits or `._~-` characters. Make each file readable only by its owner, the viewer user (mode `600`). Replace a file and restart to revoke the old token. See [client authentication](api.md#authenticate-requests) for how to send it.

```toml
[viewer.auth]
mode = "token"
reader_token_file = "reader.key"
owner_token_file = "owner.key"
```

The container can still check `/healthz` without signing in. For `/readyz` and all data checks below, use an authenticated client.

### Limit expensive requests

With or without authentication, add any of these positive integer limits. Each is a separate allowance per client, per viewer process, for 60 seconds from the first request. Unlisted groups have no limit. A client is a mapped identity in proxy mode and the socket address otherwise, so clients behind one proxy may share a limit. Restarting clears the counts.

```toml
[viewer.rate_limits]
redecode = 5
audio = 120
pictures = 60
rules = 10
alerts = 10
meaning = 5
live = 120
```

`redecode` includes reading a recording clip with **Run all readers** as well as second readings. `audio` includes call and conversation playback, audio state and cleaning requests, and listening test audio. Count each range request separately. `rules` and `alerts` cover previews, `meaning` covers queries, and `live` includes status checks and stream starts. A running stream does not spend another request each minute. Raise the limits if normal playback or polling returns `429`.

## Check it

```sh
curl http://127.0.0.1:8090/readyz
curl http://127.0.0.1:8090/api/v1/health
```

| Answer | Meaning |
| --- | --- |
| `/readyz` says `ready` | The database answers and has the right schema |
| `/readyz` says `database_unavailable` | Check `read.dsn`, the network and the database |
| `/readyz` says `wrong_schema` | The search copy is missing, belongs to another release, or `viewer_read` has no rights on it |
| A folder is `storage_missing` in `/api/v1/health` | The folder is not there or is empty. Check that the share is mounted, and the path in `.env` |
| A folder is `storage_offline` | The share did not answer within a second |
| A folder has another state | See [why a call does not play](files.md#why-a-call-does-not-play) |
| The container restarts, and its log names a setting | Correct that line of `viewer.toml`, or the owner and mode of the connection file |

The viewer starts without its media, and an absent share does not affect `/readyz`. If you mount a share after the container started, run `docker compose restart` so that the container sees it.

## Browser reports

Grafana Faro is off by default. To turn it on, add a table to the viewer's settings, set `url` to your collector's HTTP or HTTPS endpoint and restart the viewer. Use HTTPS on an HTTPS site. Do not put credentials or a fragment in the URL. **Everyone who can open the viewer can read the complete URL, including any collector key.** Use a public ingestion endpoint, not a private token. Allow the viewer origin in the collector's CORS settings.

```toml
[viewer.faro]
url = ""
name = "airsweeper"
environment = "production"
sampling_rate = 1.0
tracing = false
replay = false
replay_sampling_rate = 1.0
full_text = false
```

These are the defaults. An empty URL or a session sampling rate of zero loads no Faro code and leaves the browser security policy unchanged. Rates range from zero to one. Replay samples only sessions already selected for reporting. For example, two rates of `0.5` replay about a quarter of sessions. The scripts come from this viewer, not a CDN. If you also set a content security policy on a proxy, allow the collector origin in `connect-src` there too.

Reports identify the application by the installed package version. They include browser errors without their messages, console errors, screen changes, web vitals and request timings and statuses. `tracing` adds request spans and sends `traceparent` only to the viewer's own origin. `replay` adds masked recordings of the controls, not the radio results or audio. `full_text` only affects replay: it reveals control text and typed search text, not passwords. Read [what leaves the browser](../law-and-privacy.md#browser-reports) before turning either on.

To check delivery, open the browser's Network panel and switch screens. Look for a successful POST to the configured collector. A blocked or unavailable collector does not stop navigation. Remove the URL and restart to stop reports from newly loaded pages. Reload already open tabs too.

## Offline map

The [position map](map.md) can use one local PMTiles v3 file with [Protomaps vector tiles](https://docs.protomaps.com/basemaps/downloads). Only the machine that makes the file needs internet access. Install [pmtiles](https://docs.protomaps.com/pmtiles/cli), `curl` and `jq` there. In an empty folder, extract Great Britain up to zoom 12 for towns and roads. Allow about 300 MB for the file. The size varies with the daily build.

```sh
key=$(curl -fsSL https://build-metadata.protomaps.dev/builds.json | jq -er 'max_by(.key).key')
curl -fsSL https://download.geofabrik.de/europe/great-britain/great-britain.geojson -o gb.geojson
pmtiles extract "https://build.protomaps.com/$key" map.pmtiles --region=gb.geojson --maxzoom=12
pmtiles verify map.pmtiles
```

Copy `map.pmtiles` into the viewer's `config/` folder. The example mounts it read-only. Make it readable by the container user and add this line under `[viewer]` in `config/viewer.toml`.

```toml
map_file = "map.pmtiles"
```

Restart with `docker compose restart viewer`. The path starts at the settings file's folder. Anyone with access to the viewer can read the map file. To return to a plain grid, remove the setting and restart. A missing or unreadable file also gives a grid.

## Cleaned copies

Cleaning is off. The image has neither the model nor the Python packages that make a [cleaned copy](files.md#cleaned-copies) of an analogue call. The viewer then answers `cleaning_off` with "Cleaning is not set up on this viewer.", and everything else works, the original audio included.

To turn it on, supply both in a folder of your own. They must be made for Linux and for the processor of this machine, so make them in a container, in the folder of `compose.yml`:

1. Install Python and the packages, then fetch the model. The second command prints the model's licence and checks the download. Use the image from `.env`.

    ```sh
    mkdir listening
    docker run --rm --volume "$PWD/listening:/opt/listening" --env UV_PYTHON_INSTALL_DIR=/opt/listening/python \
        ghcr.io/astral-sh/uv:0.14.0-trixie-slim sh -ec '
            uv venv --python 3.12 /opt/listening/env
            uv pip install --python /opt/listening/env/bin/python dpdfnet==0.6.0 soundfile==0.14.0'
    docker run --rm --user root --volume "$PWD/listening:/opt/listening" ghcr.io/rknightion/airsweeper:<version> \
        listen enhance --fetch --model /opt/listening/dpdfnet2_8khz.onnx
    sudo chown -R 10001:10001 listening
    ```

2. Mount the folder in `compose.override.yml`. Its place in the container must stay the same, because the environment holds full paths. One of the packages keeps compiled code, and does not start without a folder for it.

    ```yaml
    services:
      viewer:
        environment:
          NUMBA_CACHE_DIR: /tmp/numba
        volumes:
          - {type: bind, source: ./listening, target: /opt/listening, read_only: true}
    ```

3. Name both under `[viewer]` in `config/viewer.toml`, then run `docker compose up --detach --wait --force-recreate`.

    ```toml
    cleaner = ["/opt/listening/env/bin/python", "/opt/listening/dpdfnet2_8khz.onnx"]
    ```

The original waits in `/tmp` while it is cleaned. That folder is in memory and holds up to 1 GiB. The index of a clip set (`clips.db`) is copied there too while it is read, so raise `tmpfs` if yours is larger. To turn cleaning off again, remove the `cleaner` line. The copies that exist are then not offered.

## Upgrade

!!! warning "Check the search copy before changing it"
    For the change to call observations (`0100_call-observations`), use a fresh database. Keep the previous database, recordings and result folders intact. If the loader reports `unsupported radio call layout`, do not retry in place. Reload the calls into the new database. For accepted results without original recordings, follow [Restore into a fresh database](../acceptance-export.md#restore-into-a-fresh-database).

For the changes to copy mark and member change lookups (`0102_copy-mark-lookup` and `0103_member-change-lookup`), finish loading results from older releases first. An older loader refuses a database that has a migration it does not know.

1. [Back up](#back-up) the edits.
2. Read the release notes.
3. Write down the present `VIEWER_IMAGE`, then put the new release there.
4. For an existing harvest, check the [index for faint energy](signal.md#unknown-signals) before migrating. Run `docker compose stop viewer` to stop the old viewer and its worker before changing any tables.
5. Run the matching loader first. It prepares `radio` and, where configured, `control`. Follow the [loader steps](#after-a-large-load-or-an-upgrade) before the first refresh. Point the viewer connection files at the prepared database. `viewer migrate` prepares only `viewer` and `viewer_derived`.
6. Fetch the image, migrate the viewer tables and start the new pair together.

    ```sh
    docker compose pull
    docker compose run --rm viewer viewer migrate --config /etc/airsweeper/viewer.toml
    docker compose up --detach --wait
    curl http://127.0.0.1:8090/readyz
    ```

The viewer and the search copy must have the same schema version. When the release notes name a new one, upgrade the program that loads the search copy as well.

### Apply the last-load change at viewer start

For a database with a migration history, startup applies only explicitly approved
additive changes with matching checksums. For example, `0105_last-loaded` adds a nullable
timestamp to the harvest queue. Use the manual steps above for other migrations,
including index builds or changes that need a reload. Back up first. Update the viewer
and its worker together: either older process refuses a ledger with new entries.

The viewer also recognises an empty search template from v0.6.0 on PostgreSQL 18.
Stop the old loader and replace it before loading anything. Use a read-only viewer
without an edit connection, on a database with no control or viewer schemas. The
upgrade role must own the search tables and be able to create tables in `radio`.
Set the [reader grants](#create-the-database-roles), including default privileges for
that owner. The viewer checks the table definitions and indexes and looks for rows in
every table. Only the version marker may contain a row. It installs the remaining
search tables in one transaction. For a copy with data but no migration history, use
[a separate import](#separate-import).

Add both settings under `[viewer]` in the new viewer's own configuration:

```toml
upgrade_dsn_file = "upgrade.dsn"
upgrade_volume = "/mnt/database-space"
```

Use a separate file with mode `600` for the non-superuser allowed to change the `radio`
and `control` objects and ledgers named by their pending migrations. For `0105_last-loaded`,
that role owns `radio.harvest_job` where present and can insert into `radio.migration`.
Do not grant it access to the viewer's ledgers. Startup commits that work before running
any approved `viewer` or `viewer_derived` changes through the existing non-superuser edit
connection, which owns those objects. Without an edit connection, pending changes to an
installed viewer schema need the manual upgrade steps. All connections must reach the
same writable database. Keep the read and edit roles separate from the upgrade role.
The viewer process can read the owner file, so enable this only where you trust that
process. Do not share the new configuration with older images.

Mount an empty directory from the database filesystem read-only at `upgrade_volume`.
Do not mount the database files. The viewer checks for at least 1 GiB free there before
applying the change. It cannot tell whether you mounted the right filesystem.

Use `/healthz` for liveness. While the viewer waits for the writers or applies the change,
`/readyz` returns `503` with `upgrading`. It waits up to five minutes for each writer lock.
With telemetry on, `airsweeper.viewer.upgrade` counts stages (`waiting`, `current`, `applied`
or `failed`). For `upgrade_failed`, check the log, roles, free space and migration history,
then restart. Each writer's changes commit with their ledger entries. If the edit phase
fails, retry startup after fixing it; the committed radio and control changes do not run
again. Remove both settings to return to manual upgrades.

### Separate import

If the log says `no verified search history`, the viewer could not verify an empty
template. A version number alone cannot establish which changes ran. The viewer leaves
the copy untouched. Do not create migration records by hand.

1. Keep the old database, recordings, result folders and backups intact. If the only
   copy of your results is in that database, stop here and keep using its matching image.
2. Prepare a new database. [Load saved results](../listen.md#search-a-private-copy) or
   [import the recordings](../operations.md#import-recordings) and run the readers again.
3. Point the new viewer at the new database. Check `/readyz`, search results and playback
   before switching over.

### Update the database image

When the pinned database image changes, the search extension inside each existing database must change too.

1. Stop the viewer and the loader. [Back up](#back-up) the edits and keep a full dump.
2. Recreate the database container with the new image and the same data folder.
3. Run `ALTER EXTENSION pg_search UPDATE` as the database owner in every database that has the extension, including `template1`.
4. Check that `SELECT extversion FROM pg_extension WHERE extname='pg_search'` gives the new version, then start the loader and viewer.

If a step fails, restore the dump into the old image. Do not try to move the extension back.

## After a large load or an upgrade

After migrations and a bulk load, restore or upgrade, run this on the loader
before the first refresh. Repeat it when the viewer worker has caught up.

```sh
airsweeper viewer maintain maintenance.dsn
```

Use a separate connection file owned by you with mode `0600`. Keep it outside
the viewer's configuration folder. The role must own the search tables and be
able to run `ANALYZE` on all tables in `radio` and `viewer_derived`. Do not give
these rights to the viewer's serving roles.

The command builds missing indexes concurrently so the loader can keep writing.
It indexes calls and messages on `radio.event` for plain copies and on
`radio.hot_event` for monthly replicas. Only shared harvests need the timeline
index for searched minutes. Each run refreshes planner statistics, including
those for monthly partitions. If an interrupted build leaves an invalid index,
have the database administrator repair it before running the command again.

After deployment, warm the first page before handing the viewer over. Set
`from` and `to` to whole UTC hours around a recent recording. Check that the
timeline contains the recording and the totals agree. Readiness alone only
checks the connection and schema.

```sh
api=http://127.0.0.1:8090/api/v1
span='from=2025-01-01T18:00Z&to=2025-01-02T08:00Z'
curl -fsS "$api/recordings?limit=1"
curl -fsS "$api/recordings/timeline?$span"
curl -fsS "$api/summary/counts?$span"
```

## Fill missing shapes on existing Unknown rows

Use this optional operator command after the viewer has applied `0108_unknown-shape`.
It copies measured occupied width and line spacing onto existing Unknown rows without
rebuilding the index. It leaves non-empty measurements, group membership and refresh
stamps alone. Rows without matching clear measurements stay as they are.

On a disposable search copy, use the normal viewer configuration with its non-superuser
`edit_dsn_file`. Keep the loader and refresh worker stopped if you need a pass over an
unchanging copy. Create a private checkpoint directory once:

```sh
shape_state=$(mktemp -d)
airsweeper viewer backfill-unknown-shapes --config viewer.toml \
    --checkpoint "$shape_state/continue.json" --batch-size 250 --batches 20 --apply
```

Run the same command until it reports `"done": true`. Each run defaults to one batch.
Use `--batches` to allow up to 1000 batches in one run. Each batch examines up to 250
existing Unknown rows by default (`--batch-size` accepts 1 to 1000), even when none can
be updated. The command stops when it reaches the end, the batch limit or the first
failure. On success it reports the total rows scanned and updated by that run.

Each batch commits before advancing the checkpoint. If a later batch fails, earlier
batches stay committed. Retry with the same checkpoint. If a batch query times out or
is cancelled, use a smaller `--batch-size`. If a batch committed before the checkpoint
was saved, repeating it does not write the same values again. Use a fresh checkpoint
for each database or to run another pass from the beginning. Keep the checkpoint
private. Share only the counts and completion status.

## Roll back

Check that the earlier worker can still write to the derived tables. After migration `0061_unknown`, do not restart a worker that copies faint bursts into the unknown signal table. The table now requires a family for every row. Keep the matching viewer and worker running, or move forward to a compatible release.

For a compatible rollback, put the earlier release in `VIEWER_IMAGE` and run `docker compose up --detach --wait`. The settings, connection files and folders stay as they are. If `/readyz` then says `wrong_schema`, the search copy has already moved on: go forward again, or rebuild the search copy with the earlier release.

[Restore](#back-up) the edits only if they are damaged. A restore loses every edit made since the backup.

## Back up

| What | Back up? |
| --- | --- |
| Schema `viewer` | Yes. The edits ZIP includes history, listening tests and answers, collections, catalogue records, follows, alerts, name suggestions and refusals |
| `compose.yml`, `.env` and `config/` | Yes, in a private place. The connection files hold passwords |
| Full database | [Schedule a full dump](#schedule-a-full-database-backup). The ZIP omits the search copy, the harvest queue and derived data such as transcripts |
| Files behind the records | Keep the source results, audio, clips, pictures, spectra and catalogue files separately. A restored link needs its file |
| The copies folder | Only the exports that you want to keep. Cleaned copies can be made again |

The command below writes one dated file to the copies folder, the only folder on disk the container can write to. The viewer may keep running. Copy the file to another disk.

```sh
docker compose run --rm viewer viewer backup /data --config /etc/airsweeper/viewer.toml
```

For a native installation, the [service](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-backup.service) and [timer](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-backup.timer) are optional systemd templates. Check the command path, account and configuration path first. The service account must be able to read the edit connection file outside the home directories. Install both files under `/etc/systemd/system`, then run:

```sh
systemd-analyze verify /etc/systemd/system/airsweeper-backup.{service,timer}
systemctl daemon-reload
systemctl start airsweeper-backup.service
```

Check the ZIP under `/var/lib/airsweeper-backup` and rehearse a restore on a separate database. Only then run `systemctl enable --now airsweeper-backup.timer`. It runs daily and catches up after downtime. Keep or remove older backups by hand. The timer never deletes them. Monitor free space and copy backups off the machine. This saves viewer edits only, not the full database or the recordings.

A restore needs a database without edits. To replace edits that are damaged, stop the viewer and move them aside as an administrator of the database:

```sh
docker compose stop
```

```text
ALTER SCHEMA viewer RENAME TO viewer_damaged;
CREATE SCHEMA viewer AUTHORIZATION viewer_edit;
```

Then restore and start again only if the restore succeeds.

```sh
docker compose run --rm viewer viewer restore /data/FILE.zip --config /etc/airsweeper/viewer.toml &&
    docker compose start
```

Replace `FILE.zip` with the [edits backup](edits-and-backup.md#restore) in the copies folder. If the restore fails, leave the viewer stopped. Keep both the original schema and the ZIP. Check the version and permissions before trying again in a fresh schema. The restore marks waiting and running edit jobs as failed. Check History before repeating any part of a job.

### Schedule a full database backup

The PostgreSQL custom archive includes the search copy, harvest queue and viewer edits in that database. It does not include files on disk, cluster roles or the data behind foreign tables. If the queue lives in a separate database, run a second job with its own service file and backup directory. You can make a consistent dump while writers are running, but its snapshot only includes transactions committed when it starts.

Install `pg_dump` and `pg_restore` from the source server's PostgreSQL major version. Give a dedicated login read access to all dumped schemas, tables and sequences, including new ones. In a database with row-level security, use a role that can read every row without a policy filter. A viewer serving role is not a full backup role.

Create a libpq service file with an `[airsweeper-backup]` section and explicit `host`, `dbname` and `user` settings. Add your connection's TLS settings. Put a required password in that file or refer to a separate private password file with `passfile`. Both files must be readable by the backup user only; use mode `0600` and keep them out of your home directory for the service below. Do not put passwords in arguments or the service unit.

Run the backup from the Python environment that has airsweeper installed:

```sh
python3 -m airsweeper.viewer.backup /var/lib/airsweeper-db-backup \
    --service-file /etc/airsweeper/backup.pgservice --keep 7
```

Use a private directory owned by the account running the job, on a filesystem that supports hard links. An archive appears as `airsweeper-db-*.dump` only after `pg_restore --list` can read its contents list. This is not a check of every data block. Rehearse a restore before relying on it. Failed dumps do not replace or prune earlier backups. After each successful dump, the job keeps the requested number of its own archives and ignores files it did not publish. Keep the hidden retention state with the directory. Copy good archives to a separate disk with private access, since they contain the database contents.

For a native installation, install the [full database service](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-db-backup.service) and [timer](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-db-backup.timer) under `/etc/systemd/system`. Check the Python path and account in the service; use the installed virtual environment's interpreter if needed. To change the number kept, set `AIRSWEEPER_DB_BACKUP_KEEP` in a service drop-in. To change the location, use a separate private directory and adapt the service's writable paths and command together. Verify and start the service before enabling the timer:

```sh
systemd-analyze verify /etc/systemd/system/airsweeper-db-backup.service \
    /etc/systemd/system/airsweeper-db-backup.timer
systemctl daemon-reload
systemctl start airsweeper-db-backup.service
```

After checking the archive and rehearsing its restore, run `systemctl enable --now airsweeper-db-backup.timer`. It runs daily and catches up after downtime. Check failed runs in the service journal. With [telemetry](../telemetry.md) and metrics export enabled, each run emits `radio.backup.duration` in seconds and `radio.backup.failures` (0 or 1). If a good archive is known, it also emits `radio.backup.last_success` in Unix seconds and `radio.backup.size` in bytes for that archive. Set a stable public `service.instance.id` in `OTEL_RESOURCE_ATTRIBUTES` for this job to group readings across invocations. Monitor failures, stale or missing success readings, and free space.

## Rehearse a database move

1. Take a [full dump](#schedule-a-full-database-backup) and an edits ZIP while writers are stopped. Record the PostgreSQL, extension and airsweeper versions, table counts and the time of each copy. Keep the originals until the move has passed its checks.
2. Use an isolated PostgreSQL instance with the same major version and matching extensions for the rehearsal. Match any extension settings that restrict the database name, such as `cron.database_name` for `pg_cron`. Create the roles named in the dump first, including object owners and grantees. The dump omits cluster roles and passwords, so keep role definitions separately. If the source uses non-default tablespaces, prepare them too. Use a restore administrator that can create the extensions and restore ownership and grants. Restore into a fresh database with `pg_restore --exit-on-error --dbname=restored FILE.dump`. Let the dump create its own schemas.
3. Compare the restored tables with the counts taken at backup. Check recording keys, history and spending records too. A later count from a busy database can differ even after a good restore.
4. Keep the edits from the dump unless you need a different snapshot. A ZIP replaces the whole set. To test it, use the [restore steps](#back-up) with the copy’s own connection files. Leave out the start command. Keep the old schema aside. Otherwise run the viewer migration on the copy. Check the [role grants](#create-the-database-roles) and [analyse the restored tables](#after-a-large-load-or-an-upgrade).
5. Start a separate viewer with only the copy's reading connection. This keeps the worker off. Check `/readyz`, open a recording, compare a collection and a listening result, and check the alert inbox. Mount copies of the files read-only and play a known call before relying on the move.

## Move to another machine

1. If you are moving the database as well, [rehearse the restore](#rehearse-a-database-move) first. Check that the new machine reaches the intended database and has the file share.
2. On the old machine, run `docker compose down`.
3. Copy the folder to the new machine, and keep the owner and mode of the files: `sudo rsync -a viewer/ newhost.example:viewer/`.
4. Change the folders in `.env` to where the share is mounted there. `viewer.toml` stays the same.
5. If the database is no longer on the same machine, remove `compose.override.yml` and change `host` in both connection files.
6. Run `docker compose up --detach --wait` and [check it](#check-it).

When both viewers use the same database, the edits stay there. Keep the old viewer stopped while the new worker runs. To go back, stop the new viewer first. If the database moved too, reconcile any writes made after the switch before returning to the old database.

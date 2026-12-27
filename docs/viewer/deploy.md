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

!!! warning "There is no login"
    Anyone who can reach the port can read everything in the search copy. The example makes the viewer visible on this computer only.

## Create the database roles

The viewer uses two roles. `viewer_read` can only read. `viewer_edit` can also write to the schemas `viewer` and `viewer_derived`, and nowhere else.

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

1. Make a folder, and put the [example](https://github.com/rknightion/airsweeper/blob/main/docs/viewer/compose.example.yml) in it as `compose.yml`.

    ```sh
    mkdir -p viewer/config viewer/copies
    cd viewer
    curl -fsSo compose.yml https://raw.githubusercontent.com/rknightion/airsweeper/main/docs/viewer/compose.example.yml
    ```

2. Write `.env` beside it. Name one release, not `latest`, so that you decide when to upgrade.

    ```sh
    VIEWER_IMAGE=ghcr.io/rknightion/airsweeper:<version>
    VIEWER_AUDIO=/mnt/share/audio
    VIEWER_COPIES=/mnt/share/viewer-copies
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

6. Create the viewer's own tables. You can run this again at any time: it adds only what is missing.

    ```sh
    docker compose run --rm viewer viewer migrate --config /etc/airsweeper/viewer.toml
    ```

7. Start it.

    ```sh
    docker compose up --detach --wait
    ```

### Settings of the example

| Variable in `.env` | Default | Meaning |
| --- | --- | --- |
| `VIEWER_IMAGE` | required | Image and release |
| `VIEWER_USER` | `10001:10001` | User and group that own the connection files and can read the media. Never use `0` |
| `VIEWER_ADDRESS` | `127.0.0.1:8090` | Address and port on this machine |
| `VIEWER_AUDIO`, `VIEWER_CLIPS`, `VIEWER_SPECTRUMS`, `VIEWER_PICTURES` | a folder in `media/` | Media folders, mounted read-only |
| `VIEWER_COPIES` | `copies/` | Cleaned copies and exports, the only folder the container can write to |

If the browser uses a name to reach the viewer, add that name to `hosts` in `viewer.toml`. The viewer refuses any other name. To export telemetry, put `OTEL_EXPORTER_OTLP_ENDPOINT` in `telemetry.env`. See [Telemetry](../telemetry.md).

### Reach a database in another container

Inside the viewer's container, `localhost` is the container itself. If the database runs in Docker on the same machine, join its network with a `compose.override.yml`, and use the name of the database's container as `host`:

```yaml
networks:
  default:
    external: true
    name: <database-network>
```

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
| A folder is `offline` in `/api/v1/health` | The folder is missing, empty or unreadable, or the share did not answer |
| The container restarts, and its log names a setting | Correct that line of `viewer.toml`, or the owner and mode of the connection file |

The viewer starts without its media, and an absent share does not affect `/readyz`. If you mount a share after the container started, run `docker compose restart` so that the container sees it.

## Upgrade

1. [Back up](#back-up) the edits.
2. Read the release notes.
3. Write down the present `VIEWER_IMAGE`, then put the new release there.
4. Fetch it, bring its tables up to date, start it and check it.

    ```sh
    docker compose pull
    docker compose run --rm viewer viewer migrate --config /etc/airsweeper/viewer.toml
    docker compose up --detach --wait
    curl http://127.0.0.1:8090/readyz
    ```

The viewer and the search copy must have the same schema version. When the release notes name a new one, upgrade the program that loads the search copy as well.

## Roll back

Put the earlier release in `VIEWER_IMAGE` and run `docker compose up --detach --wait`. The settings, connection files and folders stay as they are. The tables of the newer release stay too, and the earlier one ignores what it does not know. If `/readyz` then says `wrong_schema`, the search copy has already moved on: go forward again, or rebuild the search copy with the earlier release.

[Restore](#back-up) the edits only if they are damaged. A restore loses every edit made since the backup.

## Back up

| What | Back up? |
| --- | --- |
| Schema `viewer` | Yes. It is the only home of your edits |
| `compose.yml`, `.env` and `config/` | Yes, in a private place. The connection files hold passwords |
| Schemas `radio` and `viewer_derived` | No. They can be made again |
| The copies folder | Only the exports that you want to keep |

The command below writes one dated file to the copies folder, the only folder the container can write to. The viewer may keep running. Copy the file to another disk.

```sh
docker compose run --rm viewer viewer backup /data --config /etc/airsweeper/viewer.toml
```

A restore needs a database without edits. To replace edits that are damaged, stop the viewer and move them aside as an administrator of the database:

```sh
docker compose stop
```

```text
ALTER SCHEMA viewer RENAME TO viewer_damaged;
CREATE SCHEMA viewer AUTHORIZATION viewer_edit;
```

Then restore and start again:

```sh
docker compose run --rm viewer viewer restore /data/<file> --config /etc/airsweeper/viewer.toml
docker compose start
```

On a new database server, [create the roles](#create-the-database-roles) before you restore. [Edits and backup](edits-and-backup.md) says what the file holds.

## Move to another machine

1. Check that the new machine reaches the database and has the file share.
2. On the old machine, run `docker compose down`.
3. Copy the folder to the new machine, and keep the owner and mode of the files: `sudo rsync -a viewer/ newhost.example:viewer/`.
4. Change the folders in `.env` to where the share is mounted there. `viewer.toml` stays the same.
5. If the database is no longer on the same machine, remove `compose.override.yml` and change `host` in both connection files.
6. Run `docker compose up --detach --wait` and [check it](#check-it).

The edits are in the database, so they need no copying.

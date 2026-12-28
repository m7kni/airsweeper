---
description: From nothing to the web page in Docker, with or without a radio.
kind: guide
reader: operator
---

# Getting started

You need a computer with [Docker](https://docs.docker.com/get-started/get-docker/). USB radios need Docker on Linux: Docker Desktop on a Mac or on Windows does not pass USB devices to containers. The demo needs no radio.

## Choose the image

Compose and the radio and viewer examples use `ghcr.io/rknightion/airsweeper`. Pulling `latest` there does not follow a repository move. Switch to `ghcr.io/m7kni/airsweeper` only when the [release notes](https://github.com/m7kni/airsweeper/releases) confirm that address and you can pull the exact version you need.

1. Back up your data. Save the current image address and digest and keep the image locally for rollback.
2. Set `image:` in `compose.yml` to the verified address and version without the leading `v`. Run `docker compose pull` before restarting. If you build your own radio image, change its `FROM` line and rebuild it.
3. For the viewer, use the same version in `VIEWER_IMAGE` and in maintenance commands. Follow the [viewer upgrade steps](viewer/deploy.md#upgrade).

To roll back, use the saved digest rather than `latest`. Check data compatibility before restarting with `docker compose up -d`. The [viewer rollback steps](viewer/deploy.md#roll-back) explain when to rebuild the search copy.

## Try the demo

With the search extra installed, run these commands on the Docker host:

```sh
docker pull paradedb/paradedb@sha256:1dd713d6ea329e63ff60cff28c910162909aa59b4fc233b074bfeabd850fbf4c
airsweeper demo
```

The demo makes invented recordings in a fresh folder under `demo/` and analyses them. It takes a few minutes. Follow the printed link to [Sweep history](http://127.0.0.1:8080/#/sweep). Pick a signal to see when it was heard. Open **Recordings** to see each recording and use the Workbench to download a SigMF cut.

The demo uses its own temporary PostgreSQL server, never your search copy. Press Ctrl+C to stop the viewer and remove the database and its volume. Your invented recordings stay on disk. Use `--port` to choose a different viewer port. Use `--no-web --check` for the analysis check alone.

### Run both parts in Docker

Build the demo from the repository root with `just image`. This gives you `airsweeper:dev` with support for a separate database container. Do not assume that a published `latest` tag supports this setup.

With a POSIX shell and OpenSSL, run this block together. The two containers share a network but only the viewer port is published. The database listens on their own loopback address. The temporary password lasts only for the demo. No container needs access to the Docker socket.

```sh
(
  set -eu
  export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
  export AIRSWEEPER_DEMO_SIDECAR="$POSTGRES_PASSWORD"
  db=$(docker run -d -p 127.0.0.1:8080:8080 -e POSTGRES_PASSWORD \
    -e POSTGRES_DB=airsweeper_demo \
    paradedb/paradedb@sha256:1dd713d6ea329e63ff60cff28c910162909aa59b4fc233b074bfeabd850fbf4c \
    -c listen_addresses=127.0.0.1)
  trap 'docker rm -fv "$db"' EXIT
  docker run --rm --network "container:$db" -e AIRSWEEPER_DEMO_SIDECAR \
    airsweeper:dev demo
)
```

This version discards the invented recordings as well as the database when you stop it.

## Set up for a radio

Make a folder for the settings and fetch the Compose file:

```sh
mkdir airsweeper && cd airsweeper
curl -O https://raw.githubusercontent.com/m7kni/airsweeper/main/compose.yml
```

The Compose file gives the container a read-only system, a temporary folder at `/tmp` and a volume at `/data`. Keep settings and results under `/data` so they survive a restart. Commands in the same Compose project share the radio locks in `/data/locks`. If you also run [live radio](viewer/live.md), give both services the same lock folder.

Plug the radio in, then ask what airsweeper sees:

```sh
docker compose run --rm airsweeper doctor
```

It lists each radio, says whether a program is missing, and measures the disk.

### If no radio is found

The container runs as an ordinary user, so the computer has to allow ordinary users to open the radio.

1. Check that the computer itself sees it: `lsusb`. An RTL-SDR shows as `0bda:2838`, an Airspy as `1d50:60a1`.
2. Install the rules that allow access. On Debian and Ubuntu: `sudo apt install rtl-sdr airspy`. Then unplug the radio and plug it in again.
3. Those rules may allow only a group, often `plugdev`. Find its number with `getent group plugdev` and add it to `compose.yml` under `airsweeper:`, with your own number:

   ```yaml
       group_add: ["46"]
   ```

4. An RTL-SDR that Linux has taken for a television receiver says that it is busy. Run `sudo modprobe -r dvb_usb_rtl28xxu`.

## See what a sweep needs

```sh
docker compose run --rm airsweeper plan --country uk
```

This records nothing. It prints the number of slices, the time, the disk space and the memory. `--country uk` selects the bundled UK pack for this command only. To use the same pack when you start the sweep, set `country` in `config.toml` as shown below. If there is no pack for your country, use the default or [choose a local band plan](country-packs.md).

With nothing set, a sweep covers everything the radio reaches in two passes: 10 seconds on each slice, then a minute on each.

| | Airspy R2 | RTL-SDR |
| --- | --- | --- |
| First pass | 50 minutes, 27 to 60 GB | 3.3 hours, 38 GB |
| Both passes | 4.7 hours, 190 to 420 GB | 19 hours, 260 GB |

These are rounded estimates from `plan`. To begin with less, name a range in the settings.

## Choose the settings

Settings live in `config.toml` in the data volume. Write the file on your computer:

```toml
country = "uk"

[[pass]]
name = "airband"
ranges_mhz = [[118, 137]]
seconds = 30
```

Copy it into the data volume. This replaces any existing `/data/config.toml`, so include any settings you want to keep. `plan` without `--country` and `docker compose up -d` both read the saved file.

```sh
docker compose run --rm --no-deps -T --entrypoint sh airsweeper -c 'cat > /data/config.toml' < config.toml
docker compose run --rm airsweeper plan
```

You can omit whole tables. The [settings reference](configuration.md) marks the fields required when you include them.

## Sweep

```sh
docker compose up -d
docker compose logs -f
```

Open <http://localhost:8080>. Results show up as each recording is analysed. After the last pass the page stays up. Run `docker compose restart airsweeper` to sweep again. A matching unfinished pass resumes where it stopped. A finished pass starts again under the same name.

The page has no login, so only this computer can open it. To open it from the rest of your home network, change `127.0.0.1:8080:8080` to `8080:8080` in `compose.yml`. Never put it on the internet.

## Update, stop and remove

```sh
docker compose pull && docker compose up -d   # update
docker compose down                           # stop, and keep the recordings
docker compose down --volumes                 # stop, and delete every recording and result
```

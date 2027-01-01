---
description: From nothing to the web page in Docker, with or without a radio.
kind: guide
reader: operator
---

# Getting started

The demo needs no radio. The analysis-only demo can run from a checkout without Docker. The browser demo and the container setup below use [Docker](https://docs.docker.com/get-started/get-docker/). Use Docker on Linux for the USB setup shown here.

## Choose the image

The radio Compose file uses `ghcr.io/m7kni/airsweeper:main`. This tag follows the main branch. Pulling `latest` from the old address does not follow the move. To pin a release instead, check the [release notes](https://github.com/m7kni/airsweeper/releases) and confirm that you can pull the exact version you need.

1. Back up your data. Save the current image address and digest and keep the image locally for rollback.
2. Set `image:` in `compose.yml` to the verified address and version without the leading `v`. Run `docker compose pull` before restarting. If you build your own radio image, change its `FROM` line and rebuild it.
3. For the viewer, use the same version in `VIEWER_IMAGE` and in maintenance commands. Follow the [viewer upgrade steps](viewer/deploy.md#upgrade).

To roll back, use the saved digest rather than `latest`. Check data compatibility before restarting with `docker compose up -d`. The [viewer rollback steps](viewer/deploy.md#roll-back) explain when to rebuild the search copy.

## Install from source

For commands in these guides that start with `airsweeper`, use Git and [uv](https://docs.astral.sh/uv/) in a POSIX shell. From a new checkout:

```sh
git clone https://github.com/m7kni/airsweeper.git
cd airsweeper
uv sync --locked --no-dev
. .venv/bin/activate
airsweeper --help
```

The virtual environment holds the Python packages, not radio drivers or separate decoder programs. For the viewer or PostgreSQL tools, include `--extra search` when you run `uv sync`. Repeat the activation step when you open a new shell in the checkout.

## Try the demo

Run the analysis-only demo first. It writes into `demo/` under the data folder, so give each run a fresh folder. It needs no Docker or search extra.

```sh
work=$(mktemp -d)
uv run --locked --no-dev airsweeper demo --no-web --data "$work"
```

Check that the analysed count reaches the total and that the summary lists named signals. Add `--check` to require all expected names and no stored messages. Install `rtl_433` first for that check because the weather sensor detector needs it.

To inspect that same catalogue in the [built-in web page](web-page.md), run `airsweeper web --data "$work/demo"` in the same shell and stop it with Ctrl+C before using the same port again.

For a fresh sweep in the separate viewer, run these commands from the checkout on the Docker host:

```sh
docker pull paradedb/paradedb@sha256:b02c2d1c725da4332d2973e6db2494683686e850f400c1a0cea11eeea7054b37
uv run --locked --no-dev --extra search airsweeper demo
```

The browser demo makes invented recordings in a fresh folder under `demo/` within the data folder and analyses them. It takes a few minutes. Follow the printed link to [Sweep history](http://127.0.0.1:8080/#/sweep). Pick a signal to see when it was heard. Open **Recordings** to see each recording and use the Workbench to download a SigMF cut.

The demo uses its own temporary PostgreSQL server, never your search copy. Press Ctrl+C to stop the viewer and remove the database and its volume. Your invented recordings stay on disk. Use `--port` to choose a different viewer port.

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
    paradedb/paradedb@sha256:b02c2d1c725da4332d2973e6db2494683686e850f400c1a0cea11eeea7054b37 \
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

Before connecting a shared aerial, check that no receiver supplies power to it. Remove `bias_t = true` before connecting it. Read the [aerial power warning](radios.md#aerial-power). The image built from this checkout includes receive-only [HackRF support](radios.md#hackrf-and-sdrplay).

For SDRplay, follow the [offline kit setup](extra-decoders.md#add-the-sdrplay-api) before probing. If you keep a local Compose file, add the [private module mount](radios.md#hackrf-and-sdrplay). In Compose, add `./decoders:/decoders:ro` to the receiving service's `volumes` and keep the `/data` volume. Set `AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE: "1"` in its `environment` only after accepting the licence. Keep the service offline by default: remove its `ports` section and set `network_mode: none`. The web page is not reachable through that container. If you are upgrading, [remove numeric SDRplay gain settings](configuration.md#upgrade-sdrplay-gain-settings) before starting a sweep.

Once you have permission to probe, plug the radio in and ask what airsweeper sees:

```sh
docker compose run --rm airsweeper doctor
```

Look for the intended radio and its reported range. `radios: none found` is not a successful discovery even if the command exits zero. The check reports missing programs and measures disk speed and free space. It does not record samples.

### If no radio is found

The container runs as an ordinary user, so the computer has to allow ordinary users to open the radio.

1. Check that the computer itself sees it: `lsusb`. An RTL-SDR shows as `0bda:2838`, an Airspy as `1d50:60a1`.
2. Install the rules that allow access. On Debian and Ubuntu: `sudo apt install rtl-sdr airspy`. Then unplug the radio and plug it in again.
3. Those rules may allow only a group, often `plugdev`. Find its number with `getent group plugdev` and add it to `compose.yml` under `airsweeper:`, with your own number:

   ```yaml
       group_add: ["46"]
   ```

4. An RTL-SDR that Linux has taken for a television receiver says that it is busy. Run `sudo modprobe -r dvb_usb_rtl28xxu`.

### Keep USB access after reconnecting

Linux can give a reconnected radio a new USB device node. The default `devices` mapping does not pick up that node. If the recorder needs to reopen a radio after an unplug, remove the `/dev/bus/usb` entry from `devices` in `compose.yml` (and remove `devices` if empty). Under `services.airsweeper`, keep the `/data` volume and add the USB bind mount and device rule:

```yaml
volumes:
  - airsweeper:/data
  - /dev/bus/usb:/dev/bus/usb
device_cgroup_rules:
  - 'c 189:* rw'
```

Recreate the container with the updated Compose file. This exposes the whole USB bus to the container, not just the radio. Host USB permissions still apply, including any group access set above. Keep the SDRplay container offline if you use this mapping. Its [single-device probe example](extra-decoders.md#add-the-sdrplay-api) uses the narrower `--device` mapping, so check the path again after reconnecting. The bus mapping gives the recorder access to a new node but does not guarantee that an interrupted capture resumes. For [paired RSPduo recordings](radios.md#both-rspduo-tuners), start a fresh command.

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

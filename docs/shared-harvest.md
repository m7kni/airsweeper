---
description: Try a shared harvest with two workers and generated recordings, then browse the checked messages.
kind: guide
reader: operator
---

# Run a shared harvest

Try this on one Linux machine first. Two containers share the work through
PostgreSQL. The recordings are invented. You need no radio or extra decoder.
For a [local harvest](operations.md#check-known-channels) you can use SQLite alone.

## Start one worker

From an airsweeper checkout, use an ordinary account with Docker Compose v2,
`just` and Python 3.9 or later. Choose a new folder outside the checkout.
Keep this shell open for the commands below.

```sh
just image
just cluster-setup "$HOME/cluster-setup"
cd "$HOME/cluster-setup"
docker compose up -d --wait db
docker compose run --rm -T --entrypoint python prepare /example.py
docker compose run --rm -T prepare cluster-plan /input/recordings
```

The preview should include `packet-pocsag`. To use your own [authorised
recordings](law-and-privacy.md), start a fresh project and put the SigMF pairs
in `shared/input/recordings/` instead of running the example generator.
[Choose readers](operations.md#plan-a-shared-harvest) before saving the plan.
If a decoder is missing, see the [voice](listen.md) and
[paging](listen.md#save-paging-data) installation notes or select other readers.

```sh
docker compose run --rm -T prepare cluster-plan /input/recordings --output /input/jobs.jsonl
docker compose run --rm -T one cluster-check /config/node.json
harvest_control() { docker compose run --rm -T one cluster /config/node.json "$@"; }
harvest_control seed
docker compose up -d one
```

Fix any [check failures](operations.md#check-a-shared-harvest-node) before
seeding. Seed once. The queue starts paused. Keep the plan unchanged.
For slow mounted inputs, you can [stage recordings on local disk](operations.md#stage-recordings-on-local-disk).

## Add the second worker

Run these commands on the same machine to try a second worker.

```sh
docker compose run --rm -T two cluster-check /config/node.json
docker compose up -d two
```

For a [separate machine](operations.md#connect-a-second-machine), run those
two commands there instead. Use one database and one supervisor per worker name.

Compare both printed plan keys. If they match, return to the first shell.

```sh
harvest_control resume --all
harvest_control status
```

Repeat `harvest_control status` until `done` equals `total` and `errors` is empty.
The example runs quickly. One worker may finish both jobs.

## Read the results

```sh
harvest_control verify
harvest_control load
harvest_control finalise
harvest_control indexes
harvest_control status
docker compose run --rm -T migrate
docker compose up -d --wait viewer
```

Check that `loaded` equals `total` and no errors remain. The one-off
migration creates the viewer's own tables. See how the [search loader handles
text](listen.md#search-a-private-copy) when copying results to PostgreSQL.
Open [Messages](http://127.0.0.1:8090/#/messages?type=pocsag) and choose a
pager row to see its checks. The viewer uses a separate read-only login.
Keep the port on this computer. Anyone who can reach it can read the results.

## Control a longer run

- `harvest_control pause --all` freezes work and keeps leases alive.
  Continue with `harvest_control resume --all`.
- `harvest_control stop --all` exits and reserves unfinished work for its
  worker. Resume, then start the workers again with `docker compose up -d one two`
  or start each on its own machine.
- If a machine disappears during work, leave the other running. After the
  lease expires it can take over eligible jobs. For work reserved by a stop,
  confirm the old worker has gone before `harvest_control release --node two`.
- Before an update, run `harvest_control drain --all` and wait for workers
  to exit. Keep the image, plan and results. Follow the [release move](operations.md#move-a-shared-harvest-to-another-release)
  to carry accepted work forward. Changing the release alone selects another queue.

After the trial, `docker compose --profile workers --profile browse down`
stops the project. Its private files and database stay in the project folder.

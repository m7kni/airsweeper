---
description: Start the airsweeper viewer from a settings file and a private PostgreSQL connection file, and check its health.
kind: guide
reader: operator
---

# Set up the viewer

`airsweeper viewer` serves the viewer at `/` and an API over a PostgreSQL [search copy](../listen.md). To browse saved results you need the database, but no data folder, catalogue or radio.

## Before you start

- [Install from source](../getting-started.md#install-from-source) with the `search` extra, which has the PostgreSQL driver.
- Fill the search copy with [`airsweeper listen sync`](../listen.md#search-a-private-copy) or a [shared harvest](../shared-harvest.md). For an existing database, check the [upgrade requirements](deploy.md#upgrade) first.
- Create a database user that can only read the `radio` schema.

!!! warning "Access is unrestricted by default"
    Anyone who can reach the port can use all enabled features. Keep `listen` at `127.0.0.1` or [set up sharing](deploy.md#share-the-viewer).

## Start it

1. Create `read.dsn` with mode `600`, owned by the user that runs the viewer. Write the read-only PostgreSQL connection string into it. The viewer refuses a file that others can read.

2. Write `viewer.toml` beside it. See [Configuration](../configuration.md) for the port and other settings.

    ```toml
    [viewer]
    read_dsn_file = "read.dsn"
    ```

3. Start the server.

    ```sh
    airsweeper viewer --config viewer.toml
    ```

## Check it

| Address | Answer |
| --- | --- |
| `/healthz` | 200 while the process runs. It does not use the database |
| `/readyz` | 200 when the database answers and has the right schema, otherwise 503. Files and live radio do not count |
| `/api/v1/health` | The state of the database and of each [folder of files](files.md), and when each was checked |
| `/api/v1/openapi.json` | Every address of this server |

```sh
curl http://127.0.0.1:8090/readyz
```

If `/readyz` says `database_unavailable`, check the connection file and that the database is running. If it says `wrong_schema`, the search copy is missing or belongs to another version of airsweeper.

### Test the radio controls

Use a **disposable test database** for the [synthetic agent](../designs/architecture.md#radio-operations).
Running `airsweeper agent --synthetic` with both `--control-dsn-file` and `--spool` writes
invented calls to the database named in the connection file. Never give it the connection
file for your real search copy. Use a separate private spool directory for each test slot.

### Control an Airspy from Operations

After the loader creates the `control` schema, the agent's database role needs
schema usage and select, insert and update on `control.agent`. A separate viewer
editor needs schema usage, select on that table and update on its `mode` and
`revision` columns. Use a private connection file for the agent.

Configure an Airspy with `rate_hz` of at least 1000000 and antenna power off.
Choose frequencies you may receive at the centre and 48000 and 96000 Hz above it.
Then start the agent with the radio data folder and a separate positive slot:

```sh
airsweeper agent --data /srv/airsweeper --configured --radio roof \
  --control-dsn-file /private/control.dsn --slot 1 --centre-hz 100000000
```

In **Recordings**, open **Operations**. Pin holds the first centre and Resume
cycles through all three. The viewer cannot choose other frequencies. The agent
discards samples and does not accept `--spool` in this mode. A planned recording
takes priority. Restart the agent after it yields the receiver or reports a
connection or input failure. The assignment path was tested with an invented
Airspy input, not hardware.

## Browse saved results

Open `http://127.0.0.1:8090/` in a desktop browser. Under **Messages and data**, choose **Sensors** or **Meters** to compare devices and open their readings. Choose **Packets** to inspect individual packets and their checks. To see all the roles of [one radio or device](identities.md), open its identity instead. To follow a saved channel or talkgroup down to its frames, see [Trunked radio](trunked.md).

The settings above are read-only. Even with [live radio](live.md) off and no [media folders](files.md), you can search saved calls and inspect their details. To play stored audio, give the viewer access to the files.

## Start the background worker

Follow [Edits and backup](edits-and-backup.md#set-it-up) to add `edit_dsn_file`, create the tables and restart the viewer. This enables editing and starts the worker alongside the server.

On its first pass the worker reads existing recordings to build summaries and the word index. A successful `/readyz` does not mean this work has finished. If results say **Still being indexed**, check [Search coverage](search-coverage.md) and choose **Refresh coverage** before drawing conclusions from an empty search.

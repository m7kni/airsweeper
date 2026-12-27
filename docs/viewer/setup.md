---
description: Start the airsweeper viewer from a settings file and a private PostgreSQL connection file, and check its health.
kind: guide
reader: operator
---

# Set up the viewer

`airsweeper viewer` serves an API over a PostgreSQL [search copy](../listen.md). It needs no data folder, catalogue or radio. It also serves the viewer's page at `/`, whose screens are not built yet.

## Before you start

- Install airsweeper with the `search` extra, which has the PostgreSQL driver.
- Fill the search copy with `airsweeper listen sync` or a shared harvest.
- Create a database user that can only read the `radio` schema.

!!! warning "There is no login"
    Anyone who can reach the port can read everything in the search copy. Keep `listen` at `127.0.0.1`, or put the port behind something that checks who is asking.

## Start it

1. Write the connection string to a file, such as `read.dsn`. Only the user that runs the viewer may be able to read it.

    ```sh
    echo "host=database.example dbname=search user=viewer_read password=<password>" > read.dsn
    chmod 600 read.dsn
    ```

2. Write `viewer.toml` beside it. The [settings page](../configuration.md) lists every `viewer` setting.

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

To follow a saved channel, talkgroup or radio down to its frames, see [Trunked radio](trunked.md).

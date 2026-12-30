---
description: Test the airsweeper viewer against invented data, add a browser check, and time its queries on a full-size database.
kind: guide
reader: contributor
---

# Test the viewer

Browser checks run the real `airsweeper viewer` command against ParadeDB in Docker. The checks and timing runs use invented data, not recordings from a radio.

## Before you start

- Run `just setup`, start Docker and install FFmpeg for the media tests.
- For browser checks, install the Playwright browsers you want to test. Chromium is the default:

    ```sh
    uv run --locked --with playwright==1.66.1 playwright install --only-shell chromium
    uv run --locked --with playwright==1.66.1 playwright install firefox webkit
    ```

On Linux, check the audio setup before testing playback. Firefox needs a working sound output, which can be a virtual sink on a headless machine. For WebKit, check that GStreamer has both an ID3 demuxer (`id3demux`) and an MP3 decoder. A decoder alone may not handle the tagged files.

## Run the development viewer

With Docker running at `/var/run/docker.sock`, run `just viewer-dev` from the checkout.
Open the printed loopback address. Search for `type:pocsag` to see pager items from the
invented evening. In **Live radio**, tune `EX-dev` to `144.05` MHz in USB to see
its spectrum. The radio generates samples in software and never opens a device.

Each run has its own ParadeDB container, database volume, settings and data folder.
It does not use your airsweeper settings, Docker context or an existing database.
The viewer, live service and database ports are only published on loopback. They
are for development and have no login. Press Ctrl+C to stop the services and remove
the database, volume and scratch data, including recordings made during the run.
New live recordings are not analysed or loaded into the viewer's search copy.

Run `just test-viewer-dev` to check the same stack in headless Chromium. It searches
for an invented item, tunes the radio and waits for the live spectrum. It also checks
that the database container and its volumes are gone at the end.

## The invented evening

`tests/viewer/data/` makes the same evening every time from a fixed seed. Names look like EX-101, and positions lie in the open sea around 0, 0. The rows go through the same store and importer as real ones.

These numbers are fixed. `EXPECTED` in the same folder holds them for tests.

| Case | Items |
| --- | --- |
| Pager messages | 330, of which 15 failed their check |
| Radio EX-101 | 8 ordinary and 26 routine |
| Unknown group EX-U9 | 9 signals |
| Talkgroup EX-TG7 | 133 frames and 104 calls |

The evening also has these awkward cases:

- Every kind of item in every check state that it can have. Calls and unknown signals have no check.
- Encrypted calls, items without a length and frames without stored bytes.
- Six items at the same moment, and three transmissions that two receivers both heard.
- The hour in which London's clocks go back, and one hour with no recording at all.
- A recording that is loaded last although it is not the newest.
- Two radios called EX-101 on unrelated systems, and one called EX-10.

If you add a case, keep the fixed numbers. Later checks rely on them.

## Test against the database

A test that only reads takes the `evening` fixture, which is the connection string of a read-only user. A test that changes data starts its own database.

```sh
just test-search        # every file
just test-search 2/3    # the second of three database shares in CI
```

## Check a screen in a browser

```sh
just viewer-check                      # every check in Chromium
just viewer-check-share 2/4            # the second of four shares in Chromium
just viewer-check frame --shots /tmp/shots
just viewer-check frame --browser firefox
just viewer-check frame --browser webkit
```

Use `just viewer-check --help` for check names. Each invocation selects one engine. A pass in one engine says nothing about the others.

For an accessibility check, supply the unmodified `axe.min.js` from the `axe-core@4.14.1` npm package locally:

```sh
just viewer-check frame --axe ./node_modules/axe-core/axe.min.js
```

The runner verifies the file's checksum. It fails on violations reported by the selected WCAG A and AA rules on the final page of each run. It does not audit every intermediate state or prove conformance. Check keyboard use and visual appearance separately.

## Reproduce a nightly failure

The **Viewer nightly** workflow checks `main` daily at 02:23 UTC, separately from pull request checks. Chromium runs the viewer checks with axe. A separate step checks the original pages in Chromium without axe. Firefox and WebKit run the `journeys` check, including audio playback. Each browser reports its own result.

To repeat a job, check out the commit from the run and use the matching command:

```sh
just viewer-check --axe ./node_modules/axe-core/axe.min.js
just check-waterfall check-recording-calls check-table-filters check-spectrum-bands
just viewer-check journeys --browser firefox
just viewer-check journeys --browser webkit
```

## Add a browser check

To add a check, add one file, `tools/viewer/check_NAME.py`. Nothing lists it. It needs two functions:

```python
from playwright.sync_api import Page, expect

from tools.viewer.run import Viewer


def check(page: Page, viewer: Viewer) -> None:
    page.goto(viewer.url + "#/messages")
    [(failed,)] = viewer.pg.execute("SELECT count(*) FROM event WHERE checked='failed'")
    ...


def keyboard(page: Page, viewer: Viewer) -> None:
    page.goto(viewer.url)
    viewer.tab_to(page, page.get_by_role("link", name="Messages and data"))
    page.keyboard.press("Enter")
    ...
```

Both run at 1440 px in light and in dark. Each run gets a new browser profile and database connection. By default it also gets its own server and database copy, so a check may change data.

Only the paths listed in `READ_ONLY` in `tools/viewer/run.py` can share a server and a prepared snapshot within a share. `EDITS` controls the viewer, not the check. Leave a path off the list if it changes data, needs a lock or uses a different fixture. Settings hooks, edits, audio and cleaned copies always get private runs.

A run fails if the page raises an error, a request fails unexpectedly, or the page asks another site for something. `page.route` is refused, so that no check can fake the API. In `keyboard`, a click, a hover or any other pointer use fails the run, also when the page has changed since. `just viewer-check-pointer` tests that rule. New tabs that a check opens are watched in the same way.

For Chromium on Linux, install a C compiler (`cc`) and the Linux development headers. When Docker adds or removes a bridge address, Chromium can cancel even requests to the local viewer. The runner builds a small library in a temporary directory and loads it only in the test browser. It keeps Chromium from subscribing to host route changes. The viewer and database use the network as usual. Each check runs once per theme and input path. A network failure fails the run.

## Time the queries at full size

```sh
just viewer-scale --cpus 16 --memory 32
just viewer-scale messages --rows 5000000
```

By default the run makes 70 million rows, about 99% of them control frames, and needs about 80 GB of disk where Docker keeps its data. Start it by hand, on a large machine. Hosted CI does not run it. The run stops if any row lacks its recording, type, decoder or identity, because the viewer's joins would hide such rows.

It times each named query through the viewer's own code. The cold time is one run after PostgreSQL's memory and the file cache of this database are emptied. The warm times are the median and the 95th percentile of 20 runs, or of fewer for a query that uses up its 30 seconds. The output then says how many. A warm 95th percentile above the target is a miss, and the plans of its statements are printed at the end. A miss does not make the command fail, because the run only measures.

For a pass or fail result, use `--screens --concurrent` instead of timing named queries. This tests the screen reads described below during recording imports and refreshes, then again at rest. It does not time browser rendering.

```sh
just viewer-scale --screens --concurrent --rows 70000000 --cpus 8 --memory 24 --repeat 20
```

In both passes, each page needs all 20 warm readings with the 95th percentile below 1 second. A timeout fails the run even on the cold request. The command also fails if a page is missing or the warm requests under load do not overlap both imports and refreshes.

Before the queries, the run makes the summaries and search rows through the viewer's own code. It prints how long that takes, and how long the worker needs later when nothing is new, when one recording is loaded again and when the busiest identity gets a name.

The names that start with "search:" or "count:" go through the search service. It stops looking after 0.8 seconds and says how far it got, so a time near that means an unfinished answer. The other lists go straight to the items, and show what the service gains.

To time another query, add it to `QUERIES` in `tools/viewer/scale.py` with its target.

## Walk a busy night of Frames

```sh
just viewer-scale --frame-night --rows 500000 --cpus 8 --memory 24
just viewer-scale --frame-night --rows 70000000 --cpus 8 --memory 24
```

This uses the screen mix and puts a busy eight hours at the start of the month, even in the small run. It follows the desktop Frames list to the end, first while the importer replaces a recording and again after it stops. Each request in the first pass must overlap a real import. The list reads source rows, so this check does not build or time the separate hourly counts.

Every page must take less than one second. The run checks the keys and recordings in order against the database so that a repeated row cannot hide a missing one.

## Time first pages instead of queries

```sh
just viewer-scale --screens
just viewer-scale --screens messages --rows 5000000
```

`--screens` uses a different mix, with 80% trunked frames. It times each selected API read in the application, not browser rendering or network travel. For `frame-list`, `timeline-list`, `map` and `messages`, the check follows an empty page with a continuation until the first rows arrive. Map and Messages must also say the search is incomplete. The reading includes the whole walk. The continuation must have an `after` cursor, a `marker` and `searched_back_to`; the cursor must progress and the marker must remain stable. The command prints the number of GETs and elapsed time when it follows a continuation. It reports a timeout if a response is HTTP 504 or the whole walk exceeds 10 seconds. Under load, every GET in the walk is counted when checking overlap with imports and refreshes. `just viewer-scale --help` lists the page names. The full run lists and omits unavailable routes. Naming an unavailable route is an error.

A page misses its target if the warm 95th percentile reaches 1 second, any request times out (including the cold one), or the run cannot finish all the warm readings in time. Failed result checks, invalid continuations and HTTP error responses are also marked `MISS`; the run continues to the remaining pages. For HTTP errors other than 504, the `MISS` line gives the status code. Read the `MISS` marks even if the command succeeds. This mode prints no query plans.

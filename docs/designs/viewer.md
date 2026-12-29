---
kind: design
reader: contributor
design_status: built
---

# The viewer's server

This page records the design of the viewer's server. To run it, see [Set up the viewer](../viewer/setup.md).

`airsweeper viewer` is a separate command from `airsweeper web`. The page of `web` shows a data folder and its catalogue. The viewer shows the PostgreSQL search copy, and needs neither.

## Add a route

Add a file to `src/airsweeper/viewer/api/` with a `routes` list. The viewer serves it under `/api/v1`. Describe the inputs and replies in `src/airsweeper/viewer/openapi/`. The viewer writes [the API description](../viewer/api.md) once at startup and serves that file at `/api/v1/openapi.json`. The router supplies the paths, methods and path parameters. The first line of each handler's docstring is its summary.

```python
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import paging


async def newest(request: Request) -> JSONResponse:
    """List the newest items."""
    async with request.app.state.db.read() as conn:
        page = await paging.page(conn, request.query_params.get("after"), columns="e.freq_hz")
    return JSONResponse({"items": page.items, "after": page.after, "marker": page.marker})


routes = [Route("/newest", newest)]
```

Fields may be added to a reply. Changing or removing one needs `/api/v2`.

## Reads and writes

- `db.read()` gives one read-only snapshot with a time limit for each statement. `db.edit()` gives one transaction from a second pool, which exists only when an edit connection is set.
- When a browser drops a read before the reply starts, the server cancels the handler. The driver then cancels the query. A write runs to its end.
- The optional [sharing policy](../viewer/deploy.md#share-the-viewer) checks access and counts expensive requests before handlers run. Keep reads free of side effects. Classify new live or expensive routes in `viewer/access.py`.
- A write needs the content type `application/json` and an `Origin` that matches the `Host` header. The host name check and the security headers are those of the `web` page.
- Raise `Problem` for an error. Every error reply is `{"error": {"code", "message", "retry"}}`. The database driver's own text is never sent.

## Background work

The worker gives the quick and slow job queues separate connection pools. Periodic checks run
independently, with no overlap between runs of the same check. Their pool allows one edit
connection per check, including work handed off to a refresh task. Each check must use at most
one edit connection at a time. A search lock holder and its waiter can then keep their
transactions open without stopping unrelated checks from borrowing a connection.

On shutdown the worker stops starting checks and gives active checks and refreshes time to
finish. It cancels any that outlast that grace period and waits for their cleanup before closing
the pools. The job queues still finish their current step and give unfinished jobs back.

## Public identifiers

`viewer/ids.py` defines them. A database row number can change on a reload, so no reply holds one.

| Thing | Identifier |
| --- | --- |
| Item | `event_key`, 64 hexadecimal digits. The first 32 are its short key |
| Recording | `uid`, 32 hexadecimal digits |
| Identity | `scheme:network:value`, each part percent-encoded. The network is empty where it is not known |

One key can exist in two recordings. `ids.find` then returns both items with `several` set to true.

## Pages

A list runs from newest to oldest, by time, then short key, then recording. The next page starts after the last item, so items with the same time are neither repeated nor lost.

The first page also fixes a marker, the highest event number at that moment. Later pages leave out higher numbers, and `paging.arrivals` counts them. The marker is a row number, so it is encrypted inside the page token. By default a restart expires old tokens (`list_expired`). To keep them working, [configure the same paging file](../viewer/search.md) for each process serving the database.

The marker is safe because loads commit in number order. Every loader takes the same transaction lock before it draws event numbers, and holds it until it commits. A new loader must do the same. `tests/viewer/test_paging.py` runs two loads at once to prove it.

Loading a recording again replaces its rows. Its items then leave an open list and count as new arrivals.

## Reception matches

A transcript can change without a new load of its recording. The transcript follower checks the words used by the reception index separately from search rows, because a search edit can already have read the new words. It makes only the affected recordings due, and the refresh reads their current evidence rather than replaying the follower's view.

## Alert delivery

[Alerts](../viewer/edits-and-backup.md#alerts) extend follows with a condition and two shared summaries. A rule preview and save read the same search predicate as the worker. Saving records existing matches in the edit schema, so rebuilding the search copy keeps the baseline. The worker rechecks only the recording being refreshed, after the tag rules, search rows and copy decisions are ready. A later transcript also makes that recording due.

A preferred reception may change. Remember every linked public reference, including those outside the filter, and the subject for a first sighting. A match involving any remembered copy is already accounted for. Commit the keys, summary and refresh stamp together. In a separate transaction, move pending webhook counts to `viewer.alert_delivery` and clear the corresponding waiting flags. Each queued count belongs to the exact configured destination, identified by a digest of the URL.

The worker commits a short lease before sending, without holding database locks over HTTP. Only the current lease token can remove or reschedule the count. A separate periodic check picks up failed deliveries and expired leases even if no new matches arrive. See [local webhook delivery](../viewer/edits-and-backup.md#local-webhook) for what the listener can receive twice.

## Catalogue and collections

The type guide reads the taxonomy and the existing channel summary. The latter counts receptions. An imported catalogue has its own counting method, so the viewer keeps its totals separate. A source and entry name in the source's index identify one immutable entry. Only a trusted importer can register its published examples under the separate read-only examples root. The file table maps opaque identifiers to stored locations. Sample data and metadata share a download name.

A personal catalogue edit and an ordered collection each use a guarded edit slot. A collection member refers to an imported entry or to the full item key and recording pair. A link from an example to a search item needs the owner's decision. Removing a link, replacing a recording or rebuilding the search copy leaves the original evidence in place. See [Catalogue and collections](../viewer/collections.md).

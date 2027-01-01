---
description: Connect an app to the viewer, page through a search, play stored calls in the background, follow arrivals and undo edits.
kind: guide
reader: integrator
---

# Connect an app to the viewer

Use the same server address as the viewer page. Ask the operator for an address your device can reach. The viewer prints its address at startup, but a loopback address on a phone points to the phone itself. Use a trusted connection and follow the [setup guidance](setup.md).

Check `GET /readyz` for database access. Download `/api/v1/openapi.json` for the OpenAPI 3.1 description of that server. Its paths start at the server root. The examples below are relative to `/api/v1`.

## Authenticate requests

Ask the operator which [access mode](deploy.md#share-the-viewer) is in use. By default no credential is needed. In proxy mode sign in through the proxy. In token mode send `Authorization: Bearer <token>` on every request, including range requests. Alternatively, a trusted gateway can set the `viewer_token` cookie with `Path=/`, `Secure`, `HttpOnly` and `SameSite=Strict`. The viewer does not issue cookies. Send one credential only and never put a token in a URL.

- `401 unauthenticated`: supply a valid credential or sign in again.
- `403 owner_required`: readers can use `GET` and `HEAD` except under `/live`. Other methods on the native API, including previews and meaning queries, need an owner. A `writable` or `editable` flag describes server configuration, not a role grant. Owners still need the origin and JSON headers for writes.
- `429 rate_limited`: wait at least the number of seconds in `Retry-After` before asking again. Requests for other items in the same [group](deploy.md#limit-expensive-requests) count towards the same limit.

## Connect a local MCP client

The Model Context Protocol (MCP) endpoint is off by default. A request to `/mcp` then returns `404`. To enable it, add this table to the viewer configuration and restart `airsweeper viewer`:

```toml
[viewer.mcp]
enabled = true
```

Use Streamable HTTP at `http://127.0.0.1:8090/mcp` on the viewer machine. Substitute your viewer port if it differs. The viewer refuses to start with MCP unless the listener is a loopback IP address, including any `AIRSWEEPER_LISTEN` override. Never expose this route through a tunnel, proxy or forwarded port. The viewer checks the direct loopback connection and host and rejects forwarding headers. A native client can omit `Origin`. If present, it must occur once and match the viewer address, including the scheme and port.

In token mode, send a reader or owner token on every request. Both roles can browse, but neither can make changes through MCP. The viewer refuses to start if you combine MCP with proxy mode. MCP never contacts a radio. Use the native live API for connected status. `get_live_status` only reports an unconfigured service on a viewer without authentication or a live request limit.

Only enable MCP if you trust local programs to read archive metadata. A hosted model receives whatever your client shares with it, including the results it reads. Treat tool and resource data as untrusted input, never as server instructions. The server supplies no instructions from the archive.

Send `application/json` requests of at most 2 MiB by POST. Start with `initialize`, then use `tools/list` to discover the read tools and their arguments. For example, call `search_items` with `{"kind":"call","limit":5}` or use `resources/read` with `{"uri":"airsweeper://recent"}` for the latest items. Replies are JSON, without a persistent session or event stream.

If `search_items` returns `after`, pass it back with the same filters to continue. Even an empty page can have a continuation when the search runs out of time. Stop when `after` is absent.

The tools return metadata only. They omit message text, audio, identity values, storage paths and database row numbers. Use the public `key` and `recording` together for item and conversation lookups. No tool edits the archive, tunes a radio or starts a recording.

## Find and follow items

1. Start with `GET /search?q=kind%3Acall&limit=20`. For structured [search filters](search.md), encode the object once as JSON, then URL encode it as the `filter` parameter. Use times with offsets. `from` includes its instant and `to` excludes it. Read UTC timestamps with fractional seconds.
2. Keep the full `key` and `recording` together. Supply both when opening `/items/{key}?recording={recording}`. A key can occur in several recordings. A new decode can move an item.
3. Repeat the query with the returned `after`, even after a short or empty page. Stop at null. Keep tokens opaque. Counts have their own continuation. Start afresh on `410 list_expired` or `409 other_search`.
4. Keep the first page's `marker`. While the list is visible, poll `/search/arrivals` with the same filters and that marker. A positive count means more items were loaded, possibly from older recordings. Refresh from page one for a new marker. For [sorted conversations](conversation-order.md) use `/calls/conversations/arrivals`. Live radio events describe a radio, so they cannot tell you about new search results.

For example, `GET /search?q=kind%3Acall&limit=20` can return these fields when the viewer has checked part of the list but found no matches yet:

```json
{"items": [], "after": "example-token", "complete": false}
```

Ask for `GET /search?q=kind%3Acall&limit=20&after=example-token` using the actual token, URL encoded. Read each page until `after` is null. An empty `items` array alone does not mean you are done.

Use `after` for paged lists except the [literal search during calls](search.md#search-during-calls), which uses `offset`. For pictures encode the returned object as JSON, then URL encode it. You can also send its `key` and `recording` separately. For a rule preview take `after` from the list you want and include the rule `id` and `token` in the next preview. Devices, packets and sweep pages also return the same value as `next`. Sweep pages accept `offset` instead of `after`.

To check saved links together, `POST /items/resolve` with `Content-Type: application/json`
and an `Origin` matching the viewer, including the port. Send a JSON object with
`items`, a list of 1 to 200 objects each containing `key` and `recording`.
The reply's `items` follow the same order, including repeats. Read each `status`:

* `current`: the item still matches in that recording.
* `moved`: save the returned `key` and `recording`. The viewer follows a known
  move before looking for the same key in other recordings.
* `ambiguous`: ask the listener to choose from `candidates`. Each gives a key
  and recording. If `more` is true, only the first 20 are shown.
* `gone`: nothing matches in the current search copy. Keep the link if a reload
  might bring the recording back.

To share progress across devices, `POST /follows` with a name and a search.
Read `/follows/{id}` to get unseen calls and late imports. Its queue calls the
recording field `rec`. Only when the listener chooses to mark the results as seen,
post the report's `marker` to `/follows/{id}/seen`. Refresh on `409 stale`.

## Follow speech progress

`GET /coverage/speech` counts work units by model and state. When it returns a `generation`, use its `as_of` time to show the age of the totals. Pass the generation with the model and state in the JSON `speech` parameter of `GET /calls/conversations`, with `view=rows` and no other filters. The page total refers to that recount. Calls that no longer match or cannot be shown are omitted, so follow `after` even on an empty page. On `410 list_expired`, fetch new totals before reopening the list. See [Review transcripts](search-coverage.md#review-transcripts) for live review filters.

## Alert on new matches

[Preview an alert rule](search.md#alert-rules) and show the count before saving. Poll
`GET /alerts/count` for unread summaries. Read `GET /alerts` for the matching examples.
Mark a summary seen with its own marker. This leaves the follow's listening queue alone.
Read [Alerts](edits-and-backup.md#alerts) for the effect of turning a rule off and on.

## Play a stored call

Check `/items/{key}/audio/state?recording={recording}` before offering playback. When `original.state` is `available`, give the full `/items/{key}/audio?recording={recording}` URL to `AVPlayer`. On iOS enable the audio background mode, set `AVAudioSession` to `.playback` and activate it when playback begins. See [Apple's playback guide](https://developer.apple.com/documentation/avfoundation/configuring-your-app-for-media-playback).

Each available copy reports `bytes` and `etag`. The latter includes the quotes and matches the `ETag` header for that copy. The MP3 supports one byte range. To resume a download, send `Range` and the saved `ETag` in `If-Range`. Append only a matching `206` range. Replace your copy on `200`. Check the size again on `416`. Use `copy=cleaned` only when that copy is available.

## Run a listening test

[Choose calls and a comparison](listening.md#choose-calls). Post a search or selected items to `/listening/pool`, read the available models and versions at `/listening/pool/{selection}`, then post the selection and options to `/listening`.

Read `/listening/{id}` for the current question. Use its place and a slot starting at one for audio. Send the revision with each answer or undo. Choices and ratings start at zero. On a conflict, reload the question. Only show `/listening/{id}/results` when the listener asks to reveal the answers.

## Save and undo

Keep [possible names](edits-and-backup.md#read-and-decide-from-an-app) separate from saved names. The owner can accept, edit or refuse one proposal at a time. A saved suggestion returns the same change as a manual name edit.

Check `/edits/items/{key}?recording={recording}` for `available` and `writable`. Every write needs `Content-Type: application/json` and an `Origin` with the viewer's scheme and authority, including any port. For a note, `POST /changes` with `kind` set to `note`, `items` containing the key and recording, `was` set to the displayed note and `value` set to the new text. Null removes it. On `409 changed_meanwhile`, show `error.current` and `error.yours` before saving again.

Keep the change `id`. Send `{}` to `POST /changes/{id}/undo` or `POST /changes/{id}/redo`. For a `202`, poll `/jobs/{job}` then read `/changes/{id}`. Check `counts.held` for items [undo left alone](edits-and-backup.md#what-undo-does).

To retry safely, choose a fresh `Idempotency-Key` for each single or bulk change, undo or redo. This includes `POST /changes/undo` for the latest change. Use 1 to 128 ASCII letters, digits or `._~-`. Save the key, path and JSON together before sending. For example, in a native app with the viewer's origin URL, a saved UUID and the encoded note:

```swift
var request = URLRequest(url: origin.appendingPathComponent("api/v1/changes"))
request.httpMethod = "POST"
request.setValue(origin.absoluteString, forHTTPHeaderField: "Origin")
request.setValue("application/json", forHTTPHeaderField: "Content-Type")
request.setValue(savedID.uuidString, forHTTPHeaderField: "Idempotency-Key")
request.httpBody = savedNoteJSON
let (data, response) = try await URLSession.shared.data(for: request)
```

Use an origin without a path or trailing slash. If the reply is lost, resend the same request. The edit store remembers each successful reply for 24 hours, even across restarts. You get the original status and body, including any job identifier. The order of JSON object fields does not matter. Reusing the key for another operation, target or body gives `409 idempotency_conflict` and changes nothing. Use a new key for a new attempt on held items.

Without a key or after 24 hours, a repeat counts as a new write. Check history before deciding whether to send it.

## Handle changes

Use `error.code` for decisions and `error.message` for display. Back off before repeating a read when `error.retry` is true. Ignore unfamiliar response fields. Version 1 can gain fields. Changing or removing an existing field needs a new API version.

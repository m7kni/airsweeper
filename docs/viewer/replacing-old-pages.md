---
description: Find a call, report or recording from the web page in the private viewer and check which tasks still need the catalogue.
kind: guide
reader: user
---

# From the web page to the viewer

Keep using the [catalogue pages](../web-page.md) in `airsweeper web` if you have no PostgreSQL database.
The [private viewer](setup.md) reads a search copy, not the catalogue or the web page's optional SQLite snapshots.
To bring a survey across, [import the analysed catalogue](sweep.md#where-the-history-comes-from). This publishes a snapshot, not a live connection. Old bookmarks still open the old pages. They do not redirect to the viewer.

## Find the same item

1. If you have a viewer link, keep the whole address. In `#/search?item=KEY&rec=UID`, `KEY` is the public event key and `UID` is the recording identifier. One key can occur in several recordings. For the recording alone, use `#/recordings?recording=UID`.
2. If you have only a catalogue link, open it there first. A signal, group or recording number is not a viewer key. Note the UTC interval, frequency range and receiver of one visit.
3. Set the viewer clock to **UTC**. In [Search](search.md#what-you-can-type), combine `from:`, `to:` and `freq:`. Add `receiver:` if you know the receiver name in the search copy. For calls, add `kind:call` and narrow by group or radio if known.
4. Open a result and check its source and [receptions](receptions.md) before saving the viewer address. Overlap alone does not prove a match. Check **Recordings** for gaps or imports still waiting. A catalogue observation may have no corresponding item.

Keep both sets of links private. Filters can contain names or message text.

## Catalogue tasks

- **Spectrum** (`#/`). With an imported survey, viewer [Sweep history](sweep.md) has the chart, band names, visits and receiver comparisons. Without one, use the catalogue. Its sorted CSV of filtered, loaded signals exists only there. In the catalogue, **Radio** limits the curve, marks and rows, but names, strengths and visit counts still cover all radios. Viewer **Search** and [Export](export.md) work on items, not those signal rows.
- **One signal** (`#/signal/ID`). In [Sweep history](sweep.md), select a signal and choose **Show observations** for the measurements, detector scores and rival names. Use **Slices** to check detector failures. **Find calls in this recording interval** gives candidates, not a recording link. Use the search above to look for them in the viewer.
- **Unknown** (`#/unknown` and `#/unknown/ID`). The catalogue groups similar shapes and links to all unknown signals, including isolated ones. The viewer groups saved readings independently in [Unknown signals](signal.md#unknown-signals). Compare measurements, not group numbers.
- **Recordings** (`#/recordings` and `#/recordings/ID`). Filter the catalogue list even for empty recordings. Keep the detail page for sample loss, storage, quiet averages and signals heard across the range. In viewer **Recordings**, open a start time and choose **See its items** for that recording alone or **See its spectrum** for the [Workbench](signal.md#workbench).
- **Waterfalls and samples**. The catalogue lets you switch visits, zoom, adjust colours and cut a timed SigMF archive from retained samples. The viewer can zoom and adjust contrast on available spectra. [SigMF downloads](signal.md#sigmf-files) need a raw clip. They do not recover the original recording from a picture.
- **What it knows** (`#/types`). The type guide in the viewer's [Catalogue](collections.md) describes each signal type and counts its receptions. Keep the searchable detector tables for recognition limits and test evidence. Viewer search coverage does not rate detectors.
- **Signal collection**. The [offline gallery](../web-page.md#signal-collection) is a set of separate files. The viewer can show entries with their measurements, previews and downloads under **Catalogue** once an operator has imported them, and keeps your verdicts under [Collections](collections.md).

## Private snapshots

This checklist compares the two opt-in pages with the viewer. **Keep both pages for now.** A similar screen does not prove that it has the same items or answers the same question. No function has been agreed for removal. The public SQLite catalogue and the offline gallery stay even if the private pages are later retired.

### Conversations

The [old page](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/web/static/conversations.js) reads a [local, published or PostgreSQL call store](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/web/conversations.py). In the viewer, the search loader and conversation grouping write the copy used by [Calls](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/viewer/static/screens/calls.js) and the [conversation panel](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/viewer/static/panel/conversation.js).

| Old function | Viewer and proof | Difference or open work |
| --- | --- | --- |
| List newest conversations, page Older/Newer, select one, read its members, start/end, speakers, modes, channels, slot, duration and grouping reason. | **Calls** switches between conversations and individual calls. The `calls` check covers paging, time edges, metadata, duplicate receptions, why calls were joined, missing or unsafe text, and Back during a load. | Viewer conversation order starts at the newest matching call, not the start of the group. It can list an ungrouped call and show extra receptions. Do not compare by row number, group ID or count alone. |
| Search transcript words, optionally with UTC, frequency, type, talk group or sender/recipient ID; clear filters. | **Calls** searches transcripts and has time, band, type, identity and extra filters. `calls` exercises transcript search, time and frequency edges, identity scopes, combined filters and clearing. | Legacy words use a case-insensitive substring; viewer words and identities use viewer search rules. Use the correct identity scheme. Both time ranges are start-inclusive and end-exclusive; the old frequency high is inclusive and the viewer's range high is exclusive. Use an exact frequency for one channel. |
| Search checked, clear message text during a call; read the messages beside the transcript, including an excerpt if a match is past the first 100. | **Calls** offers [literal search during calls](search.md#search-during-calls) and checked messages in the conversation panel. The `during` check uses invented messages and calls. | The joined search returns one hit per conversation separately from the normal list and play queue. |
| Hide calls under 0.7 s or near silence in the feed, toggle them back on and keep one reception. | `call_visibility` compares the old feed with **Include short and silent calls**, including 0.7 s, measured quiet audio, encryption, message overlap, slot and paging boundaries. `calls` verifies copies are not repeated in the normal play queue. | The viewer keeps encrypted calls and short calls with a checked overlapping message visible as evidence. The old checkbox depended on using a published feed. Reception selection can differ. |
| Play original or cleaned audio, with gaps shortened in a joined MP3. Retry if audio does not load; do not play encrypted audio. | `calls` plays generated audio in order, skips copies and reports missing sound. `joined` compares both downloaded versions with the old route on the same generated tones. See [audio files](files.md#download-a-conversation). | The viewer plays originals by default and produces cleaned copies only for analogue calls. A joined cleaned download does not fill gaps with originals, and an encrypted or missing turn prevents a joined download. The old page could mix versions. |
| Open **Find calls in this recording interval** on a public signal visit; go back to the signal with the original filters. | `possible_matches` compares both services on one invented visit. Imported Sweep history and Recordings offer **Find possible calls**, with links to the matching calls. | The viewer also finds calls already in progress when the visit starts. Neither range query proves provenance. |
| See publication time, recordings published or waiting, radio hours and whether transcripts exist; poll for a revision and choose when to refresh without losing the player. | **Sweep history → Detectors** shows published and waiting-for-import counts for the search copy when it can read the harvest queue. The harvest status check covers accepted, failed-import and unfinished jobs. Calls has its own new-results handling. | **Not the old shared feed status.** Queue counts are not the counts from the last accepted index. No equivalent publication timestamp, radio hours, feed-wide transcript indicator or snapshot-revision notification was shown. Keep the shared feed until the operator has a replacement or agrees what can go. |

### Messages and pictures

The [old page](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/web/static/messages.js) reads [a private SQLite snapshot and a separate picture folder](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/web/messages.py), not the live harvest. The viewer reads the imported events and indexes available images in [its picture catalogue](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/viewer/refresh/pictures.py).

| Old function | Viewer and proof | Difference or open work |
| --- | --- | --- |
| List up to 50 newest checked and clear reports, with UTC, protocol, frequency, check and decoded fields. | In **Messages and data → Protocol reports**, set **Check** to **Checked and clear**. `messages` compares the first 50 satellite telemetry reports with the legacy HTTP route and checks later pages, failed/missing checks, details and Open in Search. | The snapshot has a strict protocol, reader, check and field allowlist. The viewer includes more protocols and fields. Satellite signalling and all sonde field projections were not compared end to end. Do not use a broader viewer report list as a replacement for the narrow snapshot contract without checking who uses it. |
| Filter reports and up to eight pictures together, by protocol, UTC and inclusive low/high Hz. | **Protocol reports** applies the same filters to its checked and clear reports and satellite picture gallery. `report_pictures` checks invented pictures and frequency boundaries. | The report controls use an inclusive high edge; the general search filter uses an exclusive high edge. |
| Open a satellite thumbnail at full size, or see that the PNG is unavailable. | **Pictures** shows previews, full-resolution views, PNG downloads, quality, processing runs and channel choices. `pictures` opens a dated picture with its recording key, downloads a PNG and follows a marked line to the recording. The same-harvest check proves that one checked LRPT frame gives the same timestamp, frequency, checked frame count, dimensions and RGB pixels in both stores, while a failed frame stays out. | The gallery has separate admission, file size and availability rules. No proof yet for every historical LRPT/HRPT variant or shared snapshot image mount; a snapshot without its source index cannot identify a viewer recording by itself. |
| Publish the narrow snapshot from a local harvest or the accepted shared list; read it and its images independently of the call store. | The search loader imports source results and the viewer reads its own media roots. The old Messages tests cover both local publication and shared list selection, with the last snapshot retained after rejection. | No evidence that restoring just the snapshot recreates the viewer list or picture links. Keep retained source results and their media; inventory consumers of the SQLite file and old HTTP routes before retiring them. |

### Old links

- Keep the old origin and public catalogue routes, including `#/`, `#/signal/ID`, `#/unknown`, `#/recordings` and `#/types`, and keep the offline gallery. In a separate retirement change, prove those routes still work without PostgreSQL or a viewer URL. For an imported visit, offer a clearly labelled **possible calls** link or its UTC and frequency, not an assumed match. Keep Back to the catalogue.
- `#/conversations` and `#/messages` identify the old screens, not a selected result. If their stores are not configured, the pages tell you where to find Calls or Protocol reports in the viewer and offer a return to Spectrum. They do not transfer the old filters or redirect to a viewer. The Conversations form and originating signal can be in browser history state; Messages filters stay in the form.
- `/api/conversations/KEY.mp3` and `/api/messages/pictures/NAME` return a message directing you to the viewer when their old stores are not configured. They do not redirect to a matching item. The old audio key identifies a grouping and the picture name is a content hash, so use the [search steps above](#find-the-same-item) to check an item before saving its viewer address. Keep those lookups private.
- The tests that compare the two services and the viewer picture reader still depend on old snapshot code. In particular, the viewer's picture API and index import the name and eligibility rules from `web.message_feed`. Preserve that contract and replacement coverage before deleting the snapshot module.

### Invented acceptance runs

Run from the repository root. The database commands below run on an isolated build machine with disposable data. The browser checks passed in both themes with pointer and keyboard paths; individual assertions vary by path.

| Command | Observed result |
| --- | --- |
| `heavy --remote-only -- just viewer-check release messages pictures` | 12 passed. A message opens its measured signal and its permanent bookmark reopens in a fresh browser session. Naming and tagging affects the five group calls, each evening opens the correct set, and live tune, play, record and stop reach the saved item. The fixture supplies the fake radio and stands in for harvest after Stop; this is not automatic ingest proof. Messages and picture checks are detailed above. |
| `heavy --remote-only -- just viewer-check calls` | 4 passed. Transcript search, playback, link read-back after regrouping, and the Calls filters and history. |
| `heavy --remote-only -- just viewer-check call_visibility joined possible_matches` | 12 passed. Direct comparisons with the two legacy media and call routes. |
| `heavy --remote-only -- env TEST_PARADEDB=1 OPENBLAS_NUM_THREADS=1 uv run --locked --extra search python -m pytest -q -n 0 tests/viewer/test_pictures.py::test_checked_satellite_picture_from_the_same_harvest` | 1 passed. Old snapshot publisher and HTTP route compared with new importer, picture index and HTTP route. |
| `heavy --remote-only -- env TEST_PARADEDB=1 OPENBLAS_NUM_THREADS=1 uv run --locked --extra search python -m pytest -q -n 0 tests/viewer/test_app.py::test_health_without_a_database tests/viewer/test_app.py::test_reads_against_a_database tests/viewer/test_jobs.py::test_stop_in_the_middle_and_restart tests/viewer/test_alerts.py::test_target_only_digest_survives_restart tests/viewer/test_backup.py::test_restore_into_an_empty_database tests/viewer/test_survey_status.py::test_harvest_counts_include_only_finished_results` | 6 passed. Health/readiness with and without the database, real worker restart, queued alert recovery with a stub sender, CLI edit backup and restore to an independent empty database, and harvest count scope. |
| `uv run --locked python -m pytest -q -n 0 tests/test_web_app_navigation.py tests/test_web_recording_calls.py tests/test_web_conversation_message_match.py tests/test_web_messages.py` | 24 passed. Existing public navigation and private snapshot behaviour; no production paths changed. |

No real data, radio or live deployment was used. The restore does not rehearse moving the viewer, media mounts and database to a second machine. Before retiring either page, rehearse that move against invented data, verify media and both old-link fallbacks from the destination, and agree which differences need a replacement.

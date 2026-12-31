---
description: Find a call, report or recording from the web page in the private viewer and check which tasks still need the catalogue.
kind: guide
reader: user
---

# From the web page to the viewer

Keep using the [catalogue pages](../web-page.md) in `airsweeper web` if you have no PostgreSQL database.
The [private viewer](setup.md) reads a search copy, not the catalogue or old page snapshots.
To bring a survey across, [import the analysed catalogue](sweep.md#where-the-history-comes-from). This publishes a snapshot, not a live connection.

## Find the same item

1. If you have a viewer link, keep the whole address. In `#/search?item=KEY&rec=UID`, `KEY` is the public event key and `UID` is the recording identifier. One key can occur in several recordings. For the recording alone, use `#/recordings?recording=UID`.
2. If you have only a catalogue link, open it there first. A signal, group or recording number is not a viewer key. Note the UTC interval, frequency range and receiver of one visit.
3. Set the viewer clock to **UTC**. In [Search](search.md#what-you-can-type), combine `from:`, `to:` and `freq:`. Add `receiver:` if you know the receiver name in the search copy. For calls, add `kind:call` and narrow by group or radio if known.
4. Open a result and check its source and [receptions](receptions.md) before saving the viewer address. Overlap alone does not prove a match. Check **Recordings** for gaps or imports still waiting. A catalogue observation may have no corresponding item.

Keep both sets of links private. Filters can contain names or message text.

## Catalogue tasks

- **Spectrum** (`#/`). With an imported survey, viewer [Sweep history](sweep.md) has the chart, band names, visits and receiver comparisons. Without one, use the catalogue. Its sorted CSV of filtered, loaded signals exists only there. In the catalogue, **Radio** limits the curve, marks and rows, but names, strengths and visit counts still cover all radios. Viewer **Search** and [Export](export.md) work on items, not those signal rows.
- **One signal** (`#/signal/ID`). In [Sweep history](sweep.md), select a signal and choose **Show observations** for the measurements, detector scores and rival names. Use **Slices** to check detector failures. In the visit history or **Recordings**, choose **Find possible calls**. Each match links to the call. Use Back to return. A call can already be in progress at the start of the visit.
- **Unknown** (`#/unknown` and `#/unknown/ID`). The catalogue groups similar shapes and links to all unknown signals, including isolated ones. The viewer groups saved readings independently in [Unknown signals](signal.md#unknown-signals). Compare measurements, not group numbers.
- **Recordings** (`#/recordings` and `#/recordings/ID`). Filter the catalogue list even for empty recordings. Keep the detail page for sample loss, storage, quiet averages and signals heard across the range. In viewer **Recordings**, open a start time and choose **See its items** for that recording alone or **See its spectrum** for the [Workbench](signal.md#workbench).
- **Waterfalls and samples**. The catalogue lets you switch visits, zoom, adjust colours and cut a timed SigMF archive from retained samples. The viewer can zoom and adjust contrast on available spectra. [SigMF downloads](signal.md#sigmf-files) need a raw clip. They do not recover the original recording from a picture.
- **What it knows** (`#/types`). The type guide in the viewer's [Catalogue](collections.md) describes each signal type and counts its receptions. Keep the searchable detector tables for recognition limits and test evidence. Viewer search coverage does not rate detectors.
- **Signal collection**. The [offline gallery](../web-page.md#signal-collection) is a set of separate files. The viewer can show entries with their measurements, previews and downloads under **Catalogue** once an operator has imported them, and keeps your verdicts under [Collections](collections.md).

## Private snapshots

Old `#/conversations` and `#/messages` bookmarks name the new screens and link back to Spectrum. They do not identify a result or transfer old filters. If the originating signal is still in browser history, **Back to signal** opens it.

`/api/conversations/KEY.mp3` and `/api/messages/pictures/NAME` return a moved notice with HTTP 404. The old audio key identifies a grouping and the picture name is a content hash. Neither is a viewer address. The catalogue does not look up the private item or redirect the request. Use the [search steps above](#find-the-same-item) before saving a new address.

### Conversations

| To do this | In the viewer |
| --- | --- |
| Find a conversation | Open **Calls**, then **Conversations**. Filter by time, frequency, type, group or radio. The default order uses the newest matching call, not the start of the group. Page through results or clear the filters. The time range includes the start but not the end. Word and identity searches can give different results from the old page. |
| Check the grouping | Select a call to see the members, speakers, timing, grouping reason and duplicate receptions. Use **Include short and silent calls** for calls shorter than 0.7 seconds or below −50 dBFS. Encrypted calls and calls with overlapping checked messages can already be visible. |
| Find a message during a call | Choose **Search transcripts and checked messages**. This [literal search](search.md#search-during-calls) returns one hit per conversation without changing the ordinary list or play queue. The panel lists up to 100 checked, clear messages matching the recording, frequency, time and slot when known. A later hit can appear as a separate excerpt. Check transcript availability on each call. |
| Listen or save an MP3 | Play the conversation or [download the original or cleaned version](files.md#download-a-conversation). The viewer skips duplicate receptions and shortens long pauses. A missing or encrypted turn prevents a joined download. It never substitutes an original for a missing cleaned copy. |
| Check whether new results have arrived | Open **Sweep history**, then **Detectors** for the last load, recordings loaded and waiting, and recorded hours. These refer to the search copy, not a frozen page. Refresh when ready. The notice does not replace your player. |

### Messages and pictures

In **Messages and data**, choose [Protocol reports](search.md#messages-and-batch-checks), set **Check** to **Checked and clear**, then filter by protocol, UTC and frequency. The viewer covers more reports and fields than the snapshot. Check the decoded fields on a row and use **Show more** for later pages.

The report controls include the last whole hertz you enter. In a general search range, add one hertz to that value for the exclusive upper edge. For one channel, use its exact frequency. The same report filters apply to the gallery of up to eight satellite pictures, newest first. Open a thumbnail for the full PNG, or check the [picture files](files.md#satellite-pictures) if an image is unavailable.

### Older commands

Stop scheduling the old `python -m` publishers `airsweeper.listen_feed`, `airsweeper.listen_shared` and `airsweeper.web.message_feed` before upgrading. The viewer does not use their output. Remove `AIRSWEEPER_MESSAGES` and `AIRSWEEPER_PICTURES` from the catalogue environment. Older `[web]` settings `conversation_database`, `conversation_dsn_file`, `conversation_audio` and `conversation_copies` do not enable private access.

Keep original results, media and any old snapshots private. A page snapshot alone cannot recreate the search copy. For a local store, [load the original SQLite results](../listen.md#search-a-private-copy). For a shared harvest, use the [shared loader](../shared-harvest.md). Map the [media folders](files.md) separately.

Without a search copy, [list, search and play calls locally](../listen.md#search-and-play-conversations). `airsweeper listen enhance --shared PAGE.db --results ROOT --copies COPIES` still accepts an existing shared page file with its original mount and a separate private copy directory. Supply the model and Python options as for other listening copies. The viewer makes [its own cleaned copies](files.md#cleaned-copies).

### Invented acceptance runs

The checks used invented data, not a radio or live deployment. From the repository root with the browser and disposable database prerequisites in [viewer testing](testing.md):

| Command | What passed |
| --- | --- |
| `just check-recording-calls` | Two visit intervals across midnight, both bookmark notices, Back, public navigation and the offline gallery without PostgreSQL. |
| `just viewer-check calls during call_visibility joined possible_matches messages report_pictures pictures` | Pointer and keyboard checks in both themes. These compare the viewer with expected times, messages, audio and pixels from invented fixtures. |
| `just viewer-check release messages pictures` | A message opens its measured signal, a bookmark reopens, naming and tagging affect the group, and each evening opens the right set. Simulated live tune, play, record and stop reach the saved item. The fixture stands in for harvest after Stop. |

Health, restart, queued alert recovery and restore to an independent empty database were checked with invented data. These are not a rehearsal of moving media and services to another machine.

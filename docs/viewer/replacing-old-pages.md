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

**Conversations** (`#/conversations`) searches transcripts and checked clear messages during calls. It can hide short or weak calls and plays one reception.
In the viewer, use **Calls** to switch between calls and conversations, search transcripts and [play a conversation](everyday-tasks.md#play-a-conversation-from-yesterday-evening). Check **Messages and data** for related text. Playback and [cleaned copies](files.md#cleaned-copies) depend on available files.
Compare individual calls rather than assuming identical filters, grouping or reception choices. Keep the old page for [shared feed](../web-page.md#browse-a-shared-harvest) freshness and publication counts.

**Messages** (`#/messages`). The optional [snapshot](../web-page.md#messages) filters checked clear reports and pictures by protocol, UTC and frequency. Under **Messages and data**, choose [**Protocol reports**](search.md#messages-and-batch-checks) and set **Check** to **Checked and clear**. The viewer includes protocols outside the snapshot. Try **Sensors** for readings and **Packets** for frames. Check **Map** for reported positions and **Pictures** for [available images](files.md#satellite-pictures). A snapshot report or picture number is not a viewer link.

Before retiring either private page, the owner still needs to check which reports, pictures and call matches carry over, decide how to handle differences in filtering, playback and feed status, and agree how old links should work. No function has been agreed for removal.

---
description: Follow a trunked channel, talkgroup or radio into the items that make up its counts.
kind: guide
reader: user
---

# Trunked radio

Start in Overview to see the busiest channels and groups for the chosen period. A channel is a frequency on one system, not a guess at which network used that frequency. Open a talkgroup's timeline to see calls and control activity together, or open its Frames list for the breakdown by frame type. Choose a radio in Handsets to include the items that name it as a sender or recipient as well as its calls and registrations.

Set a time range before investigating a busy network. The start is included and the end is not. Dates, system and signalling filters apply to every count in the view, not just the visible rows. Signalling filters match recorded metadata, and are useful only on systems that provide the selected field. A network in decoder metadata does not make two otherwise identical radio identities distinct in the search copy.

A long search runs in sections, newest first. When the viewer offers **Older activity**, the rankings and dates cover only the section shown. That button replaces the rankings with those for the next section. Opening a channel or identity searches the full date range again. Narrow the dates to compare totals for a specific period.

Frames and timelines load rows separately from counts. **At least** marks a partial total. Choose **Count further** to add earlier results to the total and breakdown, or keep paging without waiting for the count.

Who talks to whom is directional. It does not guess a pair when a frame has no clear sender or names several possible recipients. The date columns show the first and last matching items for that direction and type, not the lifetime of either identity.

Open an item's time to use the same detail panel as Search. The list itself has no text, locations, raw bytes or file paths. Encrypted items are marked and can still be counted. The Workbench link carries the public item key and recording together, so two recordings of the same item can be told apart.

A frame list or timeline keeps its original loading marker as you page. New imports, even those with older times, do not appear in the list until you refresh it. A recording that is replaced can lose rows from an open list. This is the [viewer paging rule](../designs/viewer.md#pages).
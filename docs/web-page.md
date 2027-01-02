---
description: A tour of the web page, the signal collection and what each view shows.
kind: guide
reader: user
---

# The web page

`airsweeper web` serves the local catalogue on port 8080 unless you change it. To look round without a radio, use the [analysis-only demo and open its catalogue](getting-started.md#try-the-demo). The browser demo starts the [separate viewer](viewer/replacing-old-pages.md) instead. Every picture here shows invented signals.

If you also have a private search copy, see [how to find the same item in the viewer](viewer/replacing-old-pages.md).

## Spectrum

The first view charts everything heard, with a mark under the chart for each signal. Drag across the chart to look closer.
If you have several radios, choose **Radio** to see its curve and only the marks and rows for signals it heard.
**All radios** shows the highest level at each frequency and the mean from the same radio.
Signal names, strengths and visit counts always cover all radios.
Choose **Back** to undo a drag without clearing your filters. Typing new frequency bounds starts a new range history.
When a band plan supplies names, they appear in a strip below the chart. Open **Bands in this range** to read even the names too long for the strip. Choose a band to see its range, then **Back** to undo. You can also hover over a frequency and press Escape to hide the reading.
When new results arrive, the view waits to refresh while you use the chart, have a control or link focused, or have scrolled down. It refreshes when you return to the top and leave the view idle.

![The spectrum view, with totals above a chart of all signals heard](images/spectrum.png)

Below the chart, the list shows each loaded signal's frequency, name, certainty, width, strength and band.
**Filter signals** matches text in the loaded rows without changing the chart or the sort order.
**Download CSV** saves only the rows that match, in table order. Choose **Show more** to search or
export further signals, including beyond 5000. If the list changes while you page through it, the
page may return to the first page and tell you. A range with no recordings shows a message instead
of a chart. If **From** is above **To**, correct the range.

![The list of signals with their names and how sure each name is](images/signals.png)

## One signal

Select a signal to see what it is, how it was found, what its name rests on and its waterfall.
The waterfall opens on the strongest observation. Expand another visit and choose **Show waterfall** to inspect it instead.
The waterfall names the selected recording and time, and reports an error if it cannot load.
Each observation names the radio. Expand it to see the recording link, gain, sample loss, clipping
and any detectors that failed or were turned off.

If the capture clipped badly, the observation warns that the receiver may have made the
signal. The signal list and chart hover also warn when every hearing came from a clipped capture.
This warning can appear on older results too. When the recorder marked where samples
went missing, analysis now examines each side separately. The times are positions in the
stored recording. A loss count alone cannot say where to split it. To check old results again
you need the samples and a full [reanalysis](operations.md), not just a change of names.
These checks used synthetic recordings.

![The page of a DMR signal, with its facts above a waterfall](images/signal.png)

For an observation with samples still kept, enter **From (s)** as the time since the start of its
recording and **Length (s)** as the duration to keep. **Download these samples** saves a SigMF pair
in a tar archive. The page starts with the whole recording where it fits, and says when it has
shortened the length to fit the 100 MB cut limit. See [Settings](configuration.md) for who may download samples.

Each visit shows its UTC interval and frequency edges. In the [viewer](viewer/sweep.md),
open **Sweep history** and choose **Find possible calls** for the visit. Overlap alone
does not identify a transmitter or prove that a call came from the same recording.

## Recordings

The list includes recordings even when nothing was found in them. **Filter recordings** searches only
loaded rows. If the list is cut off, it tells you how many recordings are loaded and how many there
are in total. Links from observations still open recordings outside the list.

![The list of recordings with their ranges, lengths and counts of signals](images/recordings.png)

## Inspect a waterfall

On either page, lower the ceiling to make a weak burst brighter, or raise the floor to hide background noise.
**Reset scale** restores the original colours. For finer frequency detail, enter **From (MHz)** and **To (MHz)** within the original range and press Enter or choose **Apply range**. You can also drag across the waterfall. The fields show the frequencies the recording can supply, which may differ slightly from what you entered. **Reset zoom** restores the original range. Neither change alters the recordings or the samples you can download.

## Conversations

Open **Calls** in the [private viewer](viewer/replacing-old-pages.md#conversations).
Without PostgreSQL you can still [search and play conversations locally](listen.md#search-and-play-conversations).

## Messages

In the viewer, open **Messages and data**, then **Protocol reports**.
See [Messages and pictures](viewer/replacing-old-pages.md#messages-and-pictures) for filters
and [older commands](viewer/replacing-old-pages.md#older-commands) for migration.

## What it knows

This view lists signal types, how well they are recognised, what they were tested against and how often they were heard.
**Filter types** searches both tables at once.

![The table of signal types with their state and test evidence](images/types.png)

## Signal collection

The collection is a separate set of files that you open in a browser. It keeps examples of each kind of signal over time. [How to build it](operations.md#keep-a-personal-signal-collection).

![The signal collection, with a small spectrogram for each entry](images/collection.png)

Each entry has its identification, its measurements and examples to look at, play or download.

![An entry for APRS with two spectrograms and an audio player](images/collection-entry.png)

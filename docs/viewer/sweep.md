---
description: Read a saved sweep, compare receivers and see what the search copy holds on the same frequency.
kind: guide
reader: user
---

# Read a sweep

Open **Sweep history** under **Examine** in airsweeper. Enter a frequency in MHz and choose **Look up**. This opens the exact frequency, including normally hidden results. You can do this before anyone imports a sweep.

You may see two kinds of evidence.

* A **signal** is the survey's grouping of peaks across visits. Select its frequency for the visits, receiver levels and neighbours within 150 kHz. Escape returns to the list. Choose **Show observations** to see each reading, including weaker peaks from the same visit. Expand a reading for its measurements, detector scores and any rival names. These belong to that reading, not to every visit. Reimport older sweeps to add the details.
* An **event** is an individual observation from the search copy. The page shows up to 20 recent events at that exact frequency, including frames. [Search](search.md) lets you explore other times and frequencies. A survey can round a frequency or group nearby peaks. Two entries at the same frequency can come from different sources.

## Find calls during a visit

In **Visits when heard**, choose **Find possible calls**. The viewer uses that visit's start and length, not the whole history of the signal. It looks either side of the visit frequency by half the saved width, rounding out to whole hertz. A snapshot keeps the centre and width, not the original edges, so an off-centre peak may give different results from the catalogue. From **One recording**, the same button uses the recording's usable band instead.

A call centre on either frequency edge counts. A call already in progress counts too, but not one ending exactly at the start or starting exactly at the end. For a call of unknown length only its start counts. A **possible match** is not proof of a shared source. This list shows no content and does not fetch audio. Select a call's start time to open it in **Calls**. This link was checked with invented data.

An app can set `links=1` on `GET /sweep/possible-calls` to include each call's `item` reference, with its `key` and `recording`.

## Explore the band

Click a band cell or choose **Zoom to band** with the keyboard. Choose **Whole sweep** to zoom out. The blue trace keeps the strongest level above the noise floor in each bin across all radios. The orange marks count bins with signals. The overview includes hidden results and stays the same when you filter the list. A blank part of the trace means no level was saved there. It cannot establish silence.

Open **Reference band plan** below the trace to see which bands overlap the view. The strip follows the zoom. The table gives each band's full range, expected types, usual channel spacing and source. A band includes its lower edge but not its upper edge. Blank space means no entry, not a quiet frequency.

This is the viewer's current reference, not the tuning **Plan** or evidence of a signal. It can differ from the band names saved at import. To match a survey, set `reference_plan` under `[viewer]` to the same country pack (the default is `generic`) or the path to the same [band plan file](../country-packs.md). Relative paths start beside the viewer settings file. Restart the viewer after a change. Anyone who can read the viewer can see the band details and sources. Changing the reference does not retune a radio, record samples or run detection.

Choose **Apply** after setting filters. Use the search box in the list for part of a name, method, band or frequency. Select a type in the list to restrict results to that exact name. Select a column heading twice to reverse the order. **Clear** returns to the latest sweep.

The **Main** and **Sensitive** scans can both report a signal. **Side by side** lets you inspect them separately. **Both, without repeats** adds only the groups marked new by the sensitive scan. This preserves the survey's decision about which results to count. It cannot identify a transmitter. **New finds** uses that same rule and counts dated first hearings, including hidden ones.

## Read the evidence

* Confidence is how the survey named a signal. A decoder lock, a waveform measurement and a likely name from the band have different strengths. A check is a separate result. A missing check says nothing about whether a decoder would pass it.
* The signal list and history show disputes, the competing type names and experimental confidence limits for the merged identification, not for weaker readings. A possible type appears there only if the signal remains unidentified. A signal-level overload warning appears in the list and history header when every saved observation came from a clipped capture. Any unclipped hearing removes that warning, and signals typed as overload keep their current display. Expand an observation to see its own warnings and hints, including whether clipping could have produced an overload product. A receiver interference warning does not establish the source of a signal.
* First and last are the starts of visits in which the survey heard the signal. The share counts those visits once each out of analysed visits covering the frequency in that scan. **On air** is the survey's estimate of time active within observations. Missing coverage leaves the share unknown.
* **Only** means exactly one radio reported a hit. Other radios may have missed the signal or never visited that frequency. The list subtracts the second radio's peak level from the first. **Radio comparison** instead takes the median difference of the two mean traces at a common tuning. It needs at least two bins where either mean exceeds 10 dB above the floor. The visits may have taken place at different times.
* **Plan** shows how many planned visits have analysis results. An absent plan or an unchecked loss is unknown. The saved plan may cover only one stage.

## Check a receiver's slices

Choose **Slices** and select a receiver. This choice does not change **Heard by** or the pair in **Radio comparison**. Rows run from low to high frequency. The totals cover every page for that receiver.

Visits at one centre frequency share a row only when both receiver and usable width match. Seconds add up across visits. Floor and gain average the available readings. Clipping shows the largest fraction of clipped samples, not the fraction of visits affected.

**Not examined** counts candidates the analyser did not check. **Disabled** lists each detector switched off on at least one visit. If any visit lacks analysis, those two answers are unknown, not zero or **None**. Import an older sweep again if it lacks these details.

## Check a quiet range

Choose **Quiet channels** to see the recordings averaged for each radio and tuning. **Quiet** means the survey found nothing above the limits shown. **Faint signal** means a peak stands out in the average. It may be part of a stronger signal. Averages help with steady signals, not short bursts or transmissions at other times.

Both answers need at least two comparable recordings, complete coverage of the recorded visits and measurable limits. Otherwise the answer is **Not enough data**. A known signal rules out quiet even when there are no faint peaks. If an older snapshot has no report, import the survey again to calculate one.

## Where the history comes from

Install the search extra and run `airsweeper viewer migrate` with the viewer settings. After analysis finishes, run this command with the survey data folder and the same viewer settings:

```sh
airsweeper viewer import-sweep DATA --config viewer.toml
```

The command reads `DATA/catalogue.db` without changing it. It uses the survey's own band plan and reads saved traces from `DATA/spectra`. A missing trace leaves a gap. An unreadable trace stops the import. The command uses the viewer's edit connection to publish all the rows together and prints the snapshot ID. Repeating an unchanged import returns the same ID without adding rows. Changes to the results, saved spectra, band plan or sample availability can produce a new snapshot. Reimport a survey to include its identification warnings and corrected on-air estimates. Earlier links still open the earlier snapshot. Keep the source for reimport after rebuilding the derived tables. A backup of viewer edits does not include them.

## Find the source recording

Choose **Source recordings** to see every visit, including failures and visits with no observations. Select a recording to see its observations. A signal's history also links each visit to its recording. Recording numbers belong to that sweep alone. They do not identify entries in the separate search copy.

**Unavailable** means the samples were removed or the importer could not find them with a usable sidecar. **Present** reports a file at import time, not a playback check. The importer does not read or copy sample data. You can still follow the links without it. For a sweep saved before recording links were added, run the import again after migrating the viewer.

## Check a slice

In **Sweep history**, choose **Detector outcomes** and enter a slice number in plan order. Each visit has its own results, even at a repeated tuning. The count of candidates not examined belongs to the whole slice. It is unknown if analysis never finished.

Failed detectors come first. Their counts are faults, not findings. The same fault in a candidate and the slice summary counts once. The viewer keeps only broad fault classes and recognises detector names from the importer’s registry. Disabled means the survey explicitly turned the detector off.

For detectors that ran, the count is saved findings. The catalogue has no log of checks that found nothing. For the same analyser version, the importer infers those runs from the slice stage and the saved channels that qualified for each built-in check. It cannot do that for outside programs or a different version. **Not examined** means there is no evidence of a check, not that the band was quiet. Import older sweeps again after migrating to see these results.

## Check detectors and licences

Choose **Detectors** in Sweep history to see the types the viewer host can recognise. Filter by name, family or detector. The benchmark marks describe published tests, not the current survey. A separate harvest worker may have different programs installed. The same panel shows how many finished harvest results are published and how many still need importing. The waiting total includes failed imports, not unfinished recordings. Missing permission or no shared queue gives no counts.

Choose **Check Ofcom register** after a frequency lookup or in a signal's history. This checks the reduced register in the UK pack, not the network or your location. A licence near a frequency suggests a possible user, not an identification.

The API serves `/api/v1/detectors`, `/api/v1/harvest` and `/api/v1/register?hz=453000000`. Give the register a `type` from the detector list to put matching emissions first.

## What the import keeps

One catalogue supplies one main scan. Each recording counts as one visit. Plan lists recorded visits, not a prediction of how many were due. For each signal the strongest observation in a visit supplies its level above the noise. Its on-air share normally comes from that observation. If samples were lost, disjoint timed observations can contribute to the same visit's share; overlapping or untimed observations do not add extra time. The list averages the visit shares. A passed check needs decoded evidence for the chosen type and a checksum or error-correcting code. The importer does not copy messages, detector fault text or register entries. Radio comparison uses the latest saved mean trace for each receiver at each tuning.

The signal list and history API replies may include `disputed`, `rivals`, `suspect`, `capped`, `hint` and `possible_overload` from the saved observations. `possible_overload` on a signal is true only when every saved observation came from a clipped capture. Observation details may include `signal_disputed`, `hint` and `possible_overload`. Older snapshots may lack these fields; a missing flag gives no signal-level warning.

The [table definitions](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/viewer/sql/derived/0069_sweep.sql) describe the snapshot. The importer accepts up to 100,000 recordings.

A snapshot holds at most 100,000 merged results, 512 band cells and 16 radios. Each cell has 128 bins in increasing frequency order. Its lower edge is `low_hz + cell * cell_hz` and its upper edge belongs to the next cell. Use null for missing levels. The viewer reads the newest import when you open the screen. Filter and page links keep the snapshot identifier so a newer import cannot change the list part way through.

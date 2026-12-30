---
description: Find a signal type in airsweeper, keep examples with your own evidence and share or export an ordered collection.
kind: guide
reader: user
---

# Recognise and save signals

Open **Catalogue** in airsweeper. Choose **Type guide** to read about a signal, see its usual width and compare that with what the receivers heard. Where an invented example is available, the picture shows frequency over time. Its sound makes changes in frequency audible.

**All in Search** opens that type with routine frames included. The catalogue counts receptions, including copies. [Search](search.md) can group copies together. A gap can also mean that no receiver was listening. Wait for indexing to finish before drawing conclusions from a zero count.

## Publish a personal collection

Check that everyone who uses the viewer may see the collection, including its notes and recordings. Set up [edits](edits-and-backup.md) and the [examples folder](files.md#published-examples). Run the import as the viewer user with write access to that folder. The running viewer only needs read access to the files.

```sh
airsweeper viewer import-catalogue collection.sqlite --config viewer.toml --source Evening
```

Choose **Evening** under **Catalogue** to see the saved sightings. The command reads the SQLite file without changing it and copies the visible examples into a new folder. Hidden examples and withheld audio stay out. Back up the copies as well as the viewer database.

An entry's measurements describe its best sighting. When its total sighting count exceeds one, **Sightings with warnings** counts affected survey and sensitive scan sightings by warning, including sightings without a saved clip. A clean example does not rule out a warning on another sighting. See how to [add warnings to a collection](../operations.md#add-new-finds). Import it under a new source name to include those warnings in the viewer. The catalogue detail and full JSON export can include `warnings` with a `label` and `count` for each warning; the ordinary catalogue list omits them.

Use a new name for each snapshot. Publishing again does not change earlier copies, even if you hid an example in the meantime. This keeps your matches attached to the examples you checked.

## Keep an example

A saved catalogue keeps its original sightings, measurements and methods. The same name can appear in more than one catalogue. Choose **With recordings** for sound, or narrow the list by band or certainty. Open the entry to see each picture at full size and download the original files. Keep the samples and metadata of each SigMF pair together.

Choose **Favourite** to save the entry or **Name and note** to describe it in your own words. These choices belong to the entry. They leave the original intact. Use the item's own detail panel for a favourite or note on one reception in Search.

**Needs a match** lists examples without a confirmed link. Searching the frequency can help you find candidates. Another receiver or another transmission can match both time and frequency. Check the recording and sample interval before choosing **Match to item**. Use **Find items** with search words or filters. Choose **Inspect item** to open a candidate in a new tab before you confirm the match. If you cannot establish the match, leave it open. The original text and clip remain available either way.

## Compare a local Artemis catalogue

Only use a catalogue you have permission to show to everyone with access to this viewer. No data or recordings come with airsweeper. The importer never downloads anything. It reads an unpacked Artemis database folder containing `data.sqlite` and, optionally, `media`. Close Artemis first. Keep this snapshot unchanged under the configured `viewer.roots.examples` folder. The viewer must have edits enabled and its database migrations applied.

```console
airsweeper viewer import-artemis /examples/reference --config viewer.toml --source 'Reference edition'
```

Use a new source name for each edition. The command stores signal names and technical values in the viewer, not descriptions, URLs or places. Catalogue exports include these values. The original pictures and audio stay in place. The viewer registers only the chosen PNG, WAV, MP3 or Ogg previews. Moving or changing the folder can break existing examples.

In **Catalogue**, open **Artemis measurements**. Each filter matches a listed value: frequency and bandwidth in Hz, modulation by name and autocorrelation period in milliseconds. Open a signal and choose **Compare examples** to put two waterfalls and their audio controls side by side. The entries are read-only. They do not count as local receptions or need a match.

The format follows the [Artemis model](https://github.com/AresValley/Artemis/blob/67d1fa95002aa46753c70524fc5146e90c36cb1b/artemis/model.py), [preview selection](https://github.com/AresValley/Artemis/blob/67d1fa95002aa46753c70524fc5146e90c36cb1b/artemis/utils/sql_utils.py) and [ACF units](https://github.com/AresValley/Artemis/blob/67d1fa95002aa46753c70524fc5146e90c36cb1b/docs/database/db_acf.md). The [database distribution](https://github.com/AresValley/Artemis-Database/blob/bd9e4906e7079044e50edf555f0adba8003463ee/README.md) describes the SQLite layout from Artemis 4.2.0 and its PNG and Ogg previews. The [Artemis software licence](https://github.com/AresValley/Artemis/blob/67d1fa95002aa46753c70524fc5146e90c36cb1b/LICENSE) is GPL version 3. Check permissions for the data and recordings separately.

## Collect the evidence

1. Open an item in Search, the type guide or a saved catalogue. Choose **Add to collection**. For several items, select the rows in Search and choose **Add selected to collection**. Select an existing list or give a new one a name. Each collection holds up to 500 items. An item already in the collection keeps its position and evidence.
2. Write down what convinced you and choose a verdict. Use **Unverified** if you still have doubts. A verdict records your judgement. It does not change the decoder's checks.
3. In **Collections**, choose the list. Use **Edit evidence** to revise a verdict and **Move up**, **Move down** or **Set position** to change the order. You can also drag one item onto another to take its position. Moves apply to the whole list, including items hidden by a filter. **Unverified** shows the outstanding verdicts. **Needs a match** is a separate question about the link to a recording.
4. Use **Share link** to select an address you can copy. It opens the current collection on the same viewer. Anyone with access to that viewer can see the evidence. Keep the link private.

**Export JSON** downloads the complete list, even when you are looking at one verdict. It includes written evidence, item keys and references to original files. **Export Markdown** makes a readable list of the evidence and verdicts. **Export ZIP** bundles both documents, without the recordings or decoded message content. Check your own notes for private information before sharing. Download the files separately. The catalogue export includes all entries from the type guide and saved catalogues. Keep both exports private.

If editing is off, ask the operator to [set up edits](edits-and-backup.md). To undo a change, press **u** or use **History** under **Tags and rules**. If another window saved first, copy your unsaved text before refreshing.

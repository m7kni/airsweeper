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
python -m airsweeper.viewer.import_catalogue collection.sqlite --config viewer.toml --source Evening
```

Choose **Evening** under **Catalogue** to see the saved sightings. The command reads the SQLite file without changing it and copies the visible examples into a new folder. Hidden examples and withheld audio stay out. Back up the copies as well as the viewer database.

Use a new name for each snapshot. Publishing again does not change earlier copies, even if you hid an example in the meantime. This keeps your matches attached to the examples you checked.

## Keep an example

A saved catalogue keeps its original sightings, measurements and methods. The same name can appear in more than one catalogue. Choose **With recordings** for sound, or narrow the list by band or certainty. Open the entry to see each picture at full size and download the original files. Keep the samples and metadata of each SigMF pair together.

Choose **Favourite** to save the entry or **Name and note** to describe it in your own words. These choices belong to the entry. They leave the original intact. Use the item's own detail panel for a favourite or note on one reception in Search.

**Needs a match** lists examples without a confirmed link. Searching the frequency can help you find candidates. Another receiver or another transmission can match both time and frequency. Check the recording and sample interval before choosing **Match to item**. Enter the full item key and recording identifier from the item's source details. If you cannot establish the match, leave it open. The original text and clip remain available either way.

## Collect the evidence

1. Open an item in Search or an entry in a saved catalogue. Choose **Add to collection**. Select an existing list or give a new one a name.
2. Write down what convinced you and choose a verdict. Use **Unverified** if you still have doubts. A verdict records your judgement. It does not change the decoder's checks.
3. In **Collections**, choose the list. Use **Edit evidence** to revise a verdict and **Move up** or **Move down** to change the order. Moves apply to the whole list, including items hidden by a filter. **Unverified** shows the outstanding verdicts. **Needs a match** is a separate question about the link to a recording.
4. Use **Share link** to select an address you can copy. It opens the current collection on the same viewer. Anyone with access to that viewer can see the evidence. Keep the link private.

**Export JSON** downloads the complete list, even when you are looking at one verdict. It includes written evidence, item keys and references to original files. Download the files separately. The catalogue export includes all entries from the type guide and saved catalogues. Keep both exports private.

If editing is off, ask the operator to [set up edits](edits-and-backup.md). To undo a change, press **u** or use **History** under **Tags and rules**. If another window saved first, copy your unsaved text before refreshing.

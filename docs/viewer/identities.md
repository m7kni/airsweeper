---
description: The page of one radio or device in the viewer, what its numbers mean, and the addresses that return them.
kind: guide
reader: contributor
---

# One radio or device

One page shows everything that one identity did, whatever its role: `#/identity?id=dmr-radio::EX-101`. An identity is a scheme and a value, so the same number on two systems has two pages. Each page links to the other. No decoder gives the network yet, so the page says that it is not known.

Link to this address wherever an identity is shown. `from` and `to` in it limit the page to a time. Without `id` the page lists the identities that have a name. A bare number, `id=EX-101`, lists the systems that use it.

## Find and compare devices

Under **Messages and data**, open **Sensors** or **Meters**. On the card list, use **Device ID or name**, **Protocol**, **Identity scheme**, reading name, unit or time, then choose **Filter readings**. **Frequency (Hz)** and **Last reception check** apply to the latest reception in scope, not to every reading. Set **Low battery** to **Yes** to find devices whose latest report is checked, clear and complete and says the battery is low. **Stale heartbeat** depends on the observed interval and the end of the range, or now if you did not set an end. Neither badge proves the current state of a device.

Sort the cards before opening **More sensors** or **More meters**. Open a card for its recent receptions and readings. **Last heard** can be newer than **Last measured**. **Compare device trends** compares devices on the current page with the same reading name and unit. [Table downloads](export.md#download-a-table-or-page) cover that page only. **Open identity** shows the other roles of the same device. **Telemetry** groups readings without a stored identity by protocol and frequency instead.

## Group identities at one station

Choose **Group identities** on each identity page and enter the same entity name, including capitals.
The links take you between systems without merging counts. **Change entity** moves one identity.
Clear the name to unlink it. These edits have undo and are included in the viewer backup.

Open **Who talks to whom** under **Heard with** to see sent and received counts for each pair.
Unknown direction means the reported roles do not point one way. The counts describe items, not
confirmed deliveries.

## What the numbers mean

- The total counts each item once, also if the item names the identity in two roles. The numbers by role can therefore add up to more.
- Routine frames are in the total and in the table. The list keeps them folded and says how many there are. A frame that the owner edited counts as ordinary, as in the search.
- Each item is one sort of thing. A frame with a position is a position, whatever else it says. After that come registration, status and reading, and the rest are control frames.
- "Heard with" counts the items that name both identities. It does not say that they belong to one person or vehicle.
- The dates change every number on the page. The other filters change only the list.
- The numbers and the list stop at the same marker. An item that arrives later is in neither until the reader loads it. Until the worker has read a new recording, its items are in the numbers but not in the list, which then says that more may appear.

## Addresses

All are under `/api/v1`.

| Address | Reply |
| --- | --- |
| `GET /identities/one` | The numbers of one `id`, with `from`, `to`, the `marker` of a search page, and `most` for how many others to name |
| `GET /identities` | The identities that have a name, or those with one `value`, with their totals |
| `GET /identities/item/{key}` | The identities that an item names, with their roles in it and their totals |

`state` is `exact`, or `stale` if new recordings could not be read in time. The numbers are then too low.

The step `identities` of the [worker](setup.md) counts by hour in `viewer_derived.identity_hour` and `met_hour`. Parts of an hour, and recordings that the worker has not read yet, are counted from the items.

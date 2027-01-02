---
description: Export a search result of the airsweeper viewer to CSV, JSON, JSONL or PCAPNG, with every field, its unit and how a CSV file holds nested values.
kind: guide
reader: user
---

# Export results

A result-list export writes one row per item to a file you can use without the viewer. A table download instead writes the rows the screen has already displayed or loaded.

## Make a file

1. In **Search**, choose **Exact** or **Fuzzy** and set the filters you want.
2. To export only some items, tick them.
3. Choose **Export** for the selected items, or for every match across pages if none are selected. Check the count on the button.
4. Choose CSV for a spreadsheet, JSON or JSONL for a program, or PCAPNG for Wireshark.

A card at the foot of the page shows how many rows are written. You can leave the page meanwhile. If your browser does not let the page store anything, the card goes when you close the page or load it again. The browser fetches the file when it is whole, and **Download** on the card fetches it again. The viewer keeps a file for up to one day.

If the page has stopped counting, or the list has changed, the dialog first says the exact number. Press **Export** again to go on.

## Download a table or page

Use the export controls next to a table in **Analysis**, **Unknown signals** or **Trunked radio** for the displayed or loaded rows, in table order. A ranking can cover the whole period while its download contains only the ranked rows shown. Check the scope beside the buttons. In **Packets**, **Export all matching packets** freezes every packet that matches the packet filters and writes full rows as a background job; **Download page as CSV** and **Download page as JSON** stay as quick downloads of the current page. In **Sensors** and **Meters**, **Download this page as CSV** uses the current page's device readings. The page downloads do not fetch other pages. For all matching items, use the result-list export above instead.

## What is in the file

- The list is fixed when you press **Export**. Items that arrive later are not added.
- What a row says is read when it is written. So a tag that you add during an export can be in it.
- `state` is `present` for an ordinary row. It is `moved` if the item has a new key since the list was made, and `moved_to` is that key. It is `gone` if the item is no longer there. Such a row has only its key and its recording.
- An encrypted item has only what everybody can hear of it: its identities, times, frequency, strength, network, type, and how it was encrypted and checked. There is no text, transcript, raw data, position, measurement or status message, and no link to sound or samples. A decoder field that the viewer does not know as harmless is left out too. The side panel follows the same rule.
- **Partial decode** means the payload check failed or was missing. Keep `fields.partial_decode.reason` and `checked` with the values in `fields.decoded`. They are not confirmed identities, positions or readings. A later item that passes its check does not change this one.
- `fields.partial_decode.fields` lists readable fields, not verified ones. Without that list, treat every field as equally uncertain. A correction count of zero is not a pass. A missing digit stays `null` in the list and the side panel shows **Missing**.
- No file has the place of a stored file. In a text it is replaced by `[stored file]`.
- Sound and samples are links. They work for as long as the viewer has the same address and the item.

If you cancel an export, or if it fails, the card says how many rows were written. There is then no file to download.

The viewer checks a file each time that a download starts. If an item whose content is in the file has turned out to be encrypted since, the viewer redacts that row before the download starts. The other rows stay in the file. An item that has only gone from the viewer does not stop a download. A PCAPNG file cannot be shortened in place, so a changed item makes it unavailable: export the items again to leave that frame out.

## JSONL and PCAPNG

JSONL writes one JSON object for each row, with no wrapper, so line tools such as `jq` can read it. Each line has the same row fields as JSON.

PCAPNG writes a Section Header Block, an Interface Description Block for each supported link type, and one Enhanced Packet Block for each clear raw frame. The link type follows the protocol: Bluetooth LE advertising, IEEE 802.15.4 with FCS for the 2.4 GHz reader and without FCS for sub-GHz frames, Z-Wave R1/R2, LoRaTap, AX.25, and GSMTAP over UDP port 4729 for GSM, TETRA, DMR and DECT. TETRA frames carry their BSCH, AACH or SCH channel subtype in the GSMTAP header. A LoRaTap version 0 header is added around stored LoRa, LoRaWAN, Meshtastic and MeshCore payload bytes, with frequency, bandwidth, spreading factor, SNR and sync word where the row has them. The BLE advertising access address is added before stored Bluetooth LE PDU and CRC bytes when the row does not already start with it. Rows without raw bytes or a known frequency, and encrypted or withheld frames, are skipped; `skipped` in the export status counts them.

## Limits

The viewer keeps up to 16 GiB of finished exports, including one extra byte per row to record what was withheld. Set `export_limit_bytes` under `[viewer]` to change this total. The viewer removes the oldest finished exports first. If a single export cannot fit on its own, it fails and the earlier files stay. Leave extra space for files still being written.

One export has up to 2,000,000 items and 8 GiB, and five can wait or run at once. An export stops if less than 1 GiB would be left on the disk. A CSV file has up to 2,000 columns. If the items have more different fields than that, use JSON or export one type at a time.

The viewer needs an edit connection and the folder `copies`. [Deploy the viewer](deploy.md) sets both.

## Fields

Times are in UTC, in the form `2025-10-26T01:30:00.000000Z`. A field without a value is `null` in JSON and an empty cell in CSV. NAME stands for a name that differs from item to item.

| Field | Meaning |
| --- | --- |
| `key` | The item. It stays the same when the search copy is built again |
| `state`, `moved_to` | See above |
| `time`, `seconds` | When it began, and how long it lasted in seconds |
| `kind` | "call", "message", "frame" or "signal" |
| `type`, `type_title`, `family`, `frame_type` | The type of signal, its name in words, its family, and the type of this frame |
| `freq_hz`, `bandwidth_hz` | Frequency and width, in hertz |
| `snr_db`, `level_db` | Strength above the noise in dB, and level in dBFS |
| `checked` | The check of the decoder: "passed", "failed", or "none" if there is no check |
| `encrypted` | Whether it is encrypted |
| `protection` | Protection tier: `clear`, `default_key`, `obfuscated`, `scrambled`, `access_restricted` or `encrypted` |
| `header_only` | Whether an encrypted item kept its clear outer headers |
| `sample_start` | The first sample of the item in its recording |
| `position.latitude`, `position.longitude` | The position in degrees, WGS 84. South and west are negative |
| `position.altitude_m`, `position.speed_kmh`, `position.course_deg` | Height in metres, speed in km/h, and course in degrees from north |
| `position.format`, `position.time` | How the position was sent, and when |
| `position.sender.id`, `position.sender.scheme`, `position.sender.value`, `position.sender.name` | Who sent it. The name is the one that you gave |
| `identities` | A list of everyone in the item. Each has `id`, `scheme`, `value`, `role`, `name`, `first_heard` and `last_heard` |
| `identities.ROLE` | Only in CSV: the `id` of everyone in that role, such as `identities.sender`, with a space between them |
| `measurements.NAME.value`, `measurements.NAME.unit`, `measurements.NAME.of` | A reading, its unit, and whose it is, with the parts of a sender |
| `texts.NAME` | The decoded text. `texts.message` is the original, also when you corrected it |
| `transcripts.NAME` | What a speech model heard: `text`, `state`, `version`, `language`, `score`, `failure` and `segments`, whose times are in seconds. The scores of two models cannot be compared |
| `call.status`, `call.slot`, `call.colour`, `call.audio_seconds` | State, time slot and colour code of a call, and the length of its sound in seconds |
| `conversation.key`, `conversation.ordinal` | The key of the first call of the conversation, and the place of this call in it, from 0 |
| `conversation.version`, `conversation.reason`, `conversation.uncertain` | The version of the grouping, why these calls are together, and whether that is a guess |
| `conversation.start`, `conversation.end` | When the conversation began and ended |
| `conversation.speaker`, `conversation.gap_seconds`, `conversation.limit_seconds` | Who spoke, the pause before the call, and the longest pause that keeps a conversation together, in seconds |
| `conversation.copy_of` | The original copy link from conversation grouping, before any choice in the viewer |
| `links.receptions` | [Receptions](receptions.md) of this transmission, including this one. Each gives the item key, recording, whether it is preferred and how it matched. Empty for separate items |
| `signal.modulation`, `signal.symbol_rate`, `signal.deviation_hz` | An unknown signal: its modulation, symbols each second, and deviation in hertz |
| `signal.sync`, `signal.layout`, `signal.frame_bits`, `signal.repeat_seconds` | Its sync word, the layout and length in bits of a frame, and the time until it repeats |
| `signal.occupied_hz`, `signal.line_hz`, `signal.evidence` | The width that it fills and the distance of its lines, in hertz, and how much is known of it |
| `signal.group`, `signal.group_note` | The group of signals like it, and the note of that group |
| `signal.detail.NAME` | What else was measured |
| `fields.NAME` | Every field of the decoder, under its own name |
| `raw_hex` | The decoded bytes, as hexadecimal digits |
| `tags`, `favourite`, `note` | A list of your tags, whether it is a favourite, and your note |
| `corrections.NAME.original`, `corrections.NAME.corrected`, `corrections.NAME.at` | A field that you corrected: what was decoded, what you wrote, and when |
| `recording.uid`, `recording.radio`, `recording.stage` | The recording, its receiver, and the stage of the sweep that made it |
| `recording.start`, `recording.seconds`, `recording.centre_hz`, `recording.rate_hz` | Its start, its length in seconds, its centre in hertz, and its samples each second |
| `recording.setup.NAME` | The settings of the receiver |
| `decoder.name`, `decoder.version` | The decoder that made the item |
| `decoder.source_key`, `decoder.copied`, `decoder.rows` | The batch in which the item was loaded: its key, when, and how many items it has |
| `decoder.runs` | A list of the program runs behind the batch: `program`, `version`, `started`, `ended` and `result` |
| `links.item` | The item in the viewer |
| `links.audio`, `links.clips`, `links.spectrum` | Its sound, its samples, and the spectrum of its recording, where they exist |

Totals over all items, such as items for each hour, are not in an export, because they do not belong to a list.

## JSON

The file is one object. `export` has the version of this form, the time and the number of items, and `items` has the rows. A dot in the table above is a level: `position.latitude` is `latitude` inside `position`. Lists, numbers and nested values are real values and not text.

Each row is on a line of its own, so a program can read a large file line by line. The rows start at the third line. Take off the comma at the end of a line. JSONL instead holds one row per line with no header or wrapper.

## CSV

A CSV file has no levels, so nested values become columns:

- Each level adds a dot, as in `fields.header.length`. A dot or backslash inside a name has a backslash in front, as in `fields.a\.b`.
- A list is JSON text in one cell.
- Yes and no are `true` and `false`.
- Text is in double quotes. A number or a cell without a value is not. So `""` is an empty text, and nothing at all is no value.
- Text that begins like a formula gets an apostrophe in front, so that a spreadsheet does not run it. That is text that starts with `=`, `+`, `-`, `@`, `|` or `%`, also after spaces, or with a tab or a new line. Text that starts with an apostrophe gets one more. To have the original, take one apostrophe off. Numbers such as -5 stay as they are.
- The columns that every file has come first, always in the same order. The others follow in the order of the alphabet.

The file is UTF-8 without a byte order mark. In Excel, use **Data**, **From Text/CSV** and choose UTF-8. A spreadsheet shows only 15 digits of a number. If you need longer ones, use JSON.

In Python, this reads a file back:

```python
import csv

with open("export.csv", newline="", encoding="utf-8") as file:
    header, *rows = csv.reader(file, quoting=csv.QUOTE_STRINGS)
plain = lambda cell: cell[1:] if isinstance(cell, str) and cell.startswith("'") else cell
rows = [dict(zip(map(plain, header), map(plain, row))) for row in rows]
```

## For a program

`POST /api/v1/exports` takes `format` (`csv`, `json`, `jsonl` or `pcapng`) and either the `selection` of a [frozen list](search.md) or `items`, up to 10,000 pairs of `key` and `recording`. `POST /api/v1/exports/packets` freezes the packets that match the packet filters into a `selection` for that export. `GET /api/v1/exports/ID` says how far it is. `file` in the reply is the address of the file, and it is `null` until the file is whole. `GET /api/v1/exports/ID/check` says whether a download may start now, or why not. The download makes the same check. `POST /api/v1/jobs/ID/cancel` stops it.

---
description: The search language of the airsweeper viewer, the filter that every screen shares, and the addresses that return rows, counts and frozen lists.
kind: guide
reader: contributor
---

# Search in the viewer

One filter serves the search box, the buttons, links, saved searches, rules and exports. The box turns text into that filter, and the reply says how each part of the text was read.

Press Ctrl+K or Command+K to find a screen, a saved view, a follow or a named identity. A frequency in MHz offers Search, Live and Sweep. Live fills in a draft. Only Tune changes the radio.

In Search, **Saved views** opens a drawer. Saving keeps the filters and sort together. Sort by frequency to work up the band, or by strength or length to see the highest measured values first. Missing measurements come last. **Compact rows** shows more of the list.

Press `j` and `k` to move, `Enter` to open the item and `x` to select it. Shift-click another checkbox to select a range. Edits refresh the results in other tabs of this viewer.

Meaning orders groups of identical text by relevance. **Hybrid ranking** combines word and meaning matches. Switch it off for meaning alone. Enter opens the latest hearing, Space shows all hearings and selecting the group selects all its hearings. Only submitting the search can send new query words.

## What you can type

| You type | It finds |
| --- | --- |
| `blue kettle` | Items with both words |
| `kett*`, `ke?tle` | A word starting with `kett`, or `ke` followed by one character and `tle` |
| `kettle -blue -tag:wrong -type:dmr` | Matches without the word, tag or type |
| `bbox:west,south,east,north` | Checked positions inside the box, including its edges. West greater than east crosses the date line |
| `near:latitude,longitude,km` | Checked positions within the radius in kilometres |
| `"blue kettle"` | Items with the phrase |
| `153.025`, `153.025 MHz`, `153025000`, `freq:153.025` | That frequency, equal to the hertz |
| `freq:153.025~5kHz` | The same with a tolerance on both sides |
| `freq:153..154`, `freq>=153 freq<154` | A band. It has its lower edge and leaves out its upper edge |
| `EX-101` | The word, or the identity or name of a radio. Never EX-1010 or EX/101 |
| `id:EX-101`, `dmr-radio::EX-101` | An identity on any system, or on one system |
| `id:EX-101 role:sender` | The identity in one role |
| `type:dmr,tetra` | Either type |
| `kind:call`, `check:none`, `receiver:NAME`, `encrypted:yes` | What the buttons set |
| `snr>=30`, `level:-70..-60`, `width>12.5kHz`, `length<5s` | Ranges of numbers |
| `on:2025-10-26`, `from:2025-10-26T20:00`, `to:...` | Times, in London unless they name a zone |
| `tag:wrong`, `has:note`, `note:kettle` | The owner's own edits |
| `has:transcript` | Clear calls with words from at least one finished transcript |
| `opcode:4`, `field.header.length:12` | A decoder's own field with exactly this value |
| `routine:yes` | Routine control frames too |

Several values of one filter mean either. Different words, identities, tags and fields must all fit. A plain number of hertz can also be an identity, so the reply lists identities with that number. Put quotes around it to search for it as a word.

For tyre reports, a short check can pass by chance. If the reader needs another report and has not found one, Search shows **Unconfirmed sensor report**. Use `routine:yes check:none` to include these reports. The viewer keeps the observation but does not count it as a confirmed reading or include it in `check:passed` alerts.

A wildcard matches within one word. Start with a letter or digit and use up to four `*` or `?` marks. Quote the whole word to search for literal punctuation. Enclose a tag name containing spaces in quotes, as in `-tag:"Not right"`. Automatic tagging rules cannot exclude tags or unqualified words, because adding a tag could then undo a match.

Bad text gives the error `bad_query` with a plain message, and `at` with the start and end of the mistake.

A bare field name works if no filter has that name. `field.` in front always means the decoder's field, such as `field.kind:x`. `src/airsweeper/viewer/fields.py` lists the fields by type.

## Rules that hold everywhere

- Exact and fuzzy are two modes. Fuzzy allows one wrong letter in words of four letters or more, and two from eight letters. A word with a digit, point, slash or dash is always exact.
- Passed, failed and no check are three states. Unknown signals and calls have no check, and that is not a failure.
- Routine frames are left out unless the filter asks for them. A frame that the owner edited shows when the filter has words, an identity, a tag or `has:`.
- A strength below 30 dB needs a start time, because nearly every item is that weak. The error `need_time` suggests a range.
- A transcript counts as what was said. The names of the speech models do not.
- A correction by the owner is found by its value, both as a word and as the field that it corrects.
- Names, tags, notes and corrections are always read from the owner's edits, in both modes. A new or changed one is found at once, and an old one is not. The search rows hold copies of some of them, but a search never uses those.
- A routine frame gets its search row at the worker's next look after its first edit. Until then a search finds the frame by its identities and by the edit, but not by the words of its type.

## Calls with words

Use `has:transcript` or the JSON filter `{"has":["transcript"]}` for search and conversations. A conversation matches when one call fits. Its `transcribed` count covers the whole conversation and counts duplicate receptions once.

On a search result for a call, `transcript` is `done` when it has words. Only this state matches. The other states are `no_speech`, `waiting`, `failed` and `not_allowed`. Encrypted calls and calls too short for reliable words are `not_allowed`. The state contains no text.

Keep the page `marker` for counts and arrivals. With this filter, a call that gets its first words after the first page stays out of later pages and the count. Arrivals include it even if the recording was already there. Conversation arrivals count each conversation that got such a call once. Start a fresh list to see the new matches.

## Historical calls

**Calls** counts historical calls that match the current filters across all pages, even when you list conversations. Grouping is not available for these older results. Choose **Calls** under **What to list** to see individual calls. To get the same count from `GET /search/count`, add `"historical": true` to the JSON filter and keep the list marker.

## Short and silent calls

**Calls** leaves out calls shorter than 0.7 seconds and calls whose measured audio peak is below −50 dBFS. The number hidden applies to the other filters across all pages. Choose **Include short and silent calls** to see them. Encrypted calls stay in the list, as do calls with a checked message on the same recording and channel during the call. If both slots are known they must agree.

The filter chooses which calls can bring a conversation into the results. Opening a conversation still shows its whole context. Without `audio_peak_dbfs` in the call metadata, silence is unknown. A weak radio signal, missing sound or a missing transcript is not evidence of silence. The search does not open audio files.

The JSON filter `call_visibility` selects `visible`, `hidden` or `all` calls. Search without this filter keeps its usual behaviour.

## Search during calls

In **Calls**, open **Search transcripts and checked messages** and enter the exact text. This case-insensitive substring search applies the current call filters and returns one hit per conversation. It searches transcripts and checked, clear messages during clear calls. Messages must share the recording and frequency, and the slot when known. The ordinary results and play queue do not change.

Open a hit and expand **Checked messages during calls** to read up to the first 100 messages. If the selected call has a later matching message, its excerpt appears separately. These paths were checked with invented data.

For an app, send `during` with 1 to 500 characters to `GET /calls/conversations`. Matches are newest first. The reply has `during`, `items` and `next`; pass `next` as `offset` until it is null. Each item has the call `key` and `recording`, the hit time `t`, `kind` and an excerpt in `text`. To include messages in `GET /items/{key}/conversation`, set `messages=1` and provide the recording. Repeat `during` only with `messages=1` to request an excerpt of a later match on the selected call. The reply gives `messages`, `more_messages` and, when applicable, `message_match`.

After upgrading, remove `sort` and `after` from requests with `during`; either gives a `400` error. Use `after` instead of `offset` for conversation cards without `during`. Send `messages` only on an individual conversation, and use `messages=1` with its `during` parameter. Invalid combinations return `400`.

## Addresses

All are under `/api/v1` and take `q` (the text), `filter` (the JSON form), `mode` (`exact` or `fuzzy`) and `zone`. With both `q` and `filter`, both must fit. If they set one button to different values, the reply is an error.

| Address | Reply |
| --- | --- |
| `GET /search` | Items and the applied `sort`: `newest` (default), `oldest`, `strongest`, `frequency`, `longest` or `shortest`. Each item says in `matched` where every part of the search was found |
| `GET /search/count` | How many items fit. With `routine`, how many routine frames were left out. With the `marker` of a page, items that were loaded after it do not count |
| `GET /search/identities` | Each identity that is meant, with its items by role and kind. One number on two systems gives two |
| `GET /search/arrivals` | How many fitting items were loaded since a page. Give its `marker` |
| `GET /search/fields` | The names for the box and the fields of each type |
| `POST /search/freeze` | Writes a fixed list for a bulk edit or an export, and gives its exact size |

### Search order

`frequency` starts at the lowest frequency. `strongest` starts at the highest signal to noise ratio. For `longest` and `shortest`, the result's `seconds` uses the audio length of a call when known, otherwise the recorded event length. A search window for an encrypted call does not count as its length. Missing measurements come last in both directions.

Equal measurements show the newest item first. At the same instant, the item and then recording identifiers break ties in descending order. `oldest` reverses the whole time order. If several tunings match one transmission, the winning tuning keeps its own place in the order, even when a copy falls on another page.

Pass `after` with the same filter and order. Start again on `409 other_search` if either changed, or `410 list_expired` if the ordered page boundary disappeared or its sort value changed. A reply without `sort` does not confirm the requested order.

### Alert rules

The [alert guide](edits-and-backup.md#alerts) explains when each rule fires. Writes use JSON and need an Origin matching the viewer. An alert can use any exact or fuzzy search.

1. Send a draft to `POST /alerts/preview`. Supply `name`, `when` and optionally `search` with the same `q`, `filter`, `mode` and `zone` as Search. To use an existing follow, supply its UUID as `follow` in place of `name` and `search`.
2. Show the historical `count` and sample `items`. Open an item by its `key` and `recording`. Send the same draft with the returned `token` to `POST /alerts/save`. Keep the returned `id`. On `409 stale_preview`, preview again.
3. Read `GET /alerts/count` for the number of unread summaries. `GET /alerts` returns the rules and each one's `enabled`, `revision`, `unread` and `seen`. An absent summary is null. Reading leaves the shared state alone.
4. Send the displayed unread `marker` in a JSON object to `POST /alerts/{id}/seen`. Refresh on `409 stale`. To pause only the rule shown, send its `revision` in a JSON object to `POST /alerts/{id}/off-if-current`. On `409 stale_preview`, refresh the alert; pending work is unchanged. If an older viewer returns `404`, do not fall back to the unchecked `POST /alerts/{id}/off`. That route accepts an empty object and pauses without checking the revision. To resume, preview and save with the alert ID as `follow`. Use `DELETE /alerts/{id}` to forget it.

The condition `when` is `match`, `group`, `identity`, `protocol`, `rare`, `pause`, `word` or `similar`. A pause needs `minutes` from 1 to 525600. A word needs `word`. Similarity needs a `group` UUID or a `source` object with the signal's `key` and `recording`.

```json
{"name":"Returning group","when":"pause","minutes":60,"search":{"q":"id:dmr-group::EX-TG7"}}
```

### Messages and batch checks

Choose **Protocol reports** in **Messages and data** to see APRS, ACARS, VDL2, LoRa, mesh, satellite and
radiosonde reports, including frames without message text. Select a row for details. The default
message list stays the same.

Set **Check** to **Checked and clear** and apply the filters. Unlike **Passed**, this also
requires the report to be clear. Choose **Any** to include failed and missing checks again.
This changes which reports appear, not which fields you can read. The viewer counts
all matches and lets you page through them. The report controls accept an inclusive
upper frequency in whole hertz. The general search filter's upper edge is exclusive.
If you used the old Messages page, see [how to transfer its filters](replacing-old-pages.md#messages-and-pictures).

With **Checked and clear**, the same protocol, UTC and frequency filters also show up to
eight matching satellite pictures, newest first. Open a thumbnail for the full-size image.
A picture can become unavailable after it is listed. This was checked with invented pictures.

For the report list through `GET /messages`, set `message_group` to `"reports"` in the JSON
filter. Add `checked_clear: true` for checked and clear reports only.
The optional `report` field summarises visible metadata, such as a spreading factor or frame number.
This list does not include text previews.

Send the same filter and the report page's `marker` to `GET /messages/pictures` for the
matching gallery, independently of the report page size. Fetch pixels separately with
the picture's `recording` and `key` through `/pictures/{recording}/{key}/image`.

`GET /messages` adds message previews and the handset payload state to the same paged list.
It defaults to `message_group: "messages"` in the JSON filter. Use `"pages"` for pager addresses
without text or `"batches"` for checks of whole batches. A checked batch does not establish a
message. A passed check on an incomplete handset text can cover only the header.

Use the returned filter and marker with `/search/count`. Open in Search keeps the group and
all the other filters. The original text and any owner correction stay side by side in item details.

### Unfinished answers

A search has a budget of 0.8 seconds. If that is not enough, `complete` is false and `after` goes on from there. Keep going until `after` is null, even on a short or empty page. For a time order, `searched_back_to` gives the time reached when known. For other orders it is null.

An empty and finished search says why in `empty`:

| Value | Meaning |
| --- | --- |
| `no_matches` | Receivers recorded in this time, and nothing fits |
| `no_capture` | Nothing was recorded in this time |
| `indexing` | Recordings still wait to be loaded or read, so there may be more |

A count has one of four states:

| State | Meaning |
| --- | --- |
| `exact` | The number is complete |
| `at least` | There are more than 10,000, and counting stopped |
| `stale` | The search rows are behind the loaded items |
| `working` | The number so far. Ask again with `after` to go on |

`after` belongs to one filter and one kind of request. Another search refuses it.

### Keep lists open across restarts

By default, each process uses a temporary key. After a restart you must reload the list. To keep open lists and follow markers working, set `AIRSWEEPER_PAGING_KEY_FILE` to the path of a private file containing 32 random bytes as 64 hexadecimal digits. Only the owner may read it. Relative paths start at the settings folder.

Give every viewer serving the same database the same file. In a container, mount it read-only. Do not share it between databases. Replacing the file and restarting invalidates old markers.

## How it stays quick

`query/match.py` turns a filter into one SQL condition. That condition decides what fits, for pages, counts and frozen lists alike. `query/walk.py` only chooses where to look first:

- Edits, for tags and the like, and for words that the owner wrote. Separate word indexes on tags and current edit values narrow the candidates before the reader checks punctuation and which correction fields it may show.
- The loader's index by identity, when routine frames count too.
- The search rows, for words in the item itself and for identities without routine frames.
- The items themselves, one stretch of time after another. Each step grows or shrinks with the time that the last one took.

An item can come from two of these, and the list then has it once.

To add a filter, add it to `Filter` in `query/filter.py`, its condition in `query/match.py`, its name for the box in `query/parse.py`, and a case in `tests/viewer/test_search.py`. That test then checks it alone and together with every other filter.

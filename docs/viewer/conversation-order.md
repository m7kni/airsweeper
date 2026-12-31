---
kind: reference
reader: integrator
---

# Conversation order

Use `GET /calls/conversations?sort=longest&limit=20` to find conversations with the most matching audio. Each reply includes `sort`. If it is missing, the viewer has not confirmed the order.

| `sort` | First conversation |
| --- | --- |
| `newest` (default) | The one with the latest matching call |
| `oldest` | The one with the earliest matching call |
| `longest` | The most matching audio |
| `shortest` | The least matching audio |
| `most_calls` | The most matching calls |

The viewer applies your [search filters](search.md), including `call_visibility`, before ranking. Length is the sum of the audio lengths of matching calls. Duplicate receptions count once, even if several fit. If only a copy matches, it still counts. Where the audio length is missing, the viewer uses the call duration or zero if neither is known. Ties in length or count put the latest matching call first.

The card still describes the whole conversation. Its `seconds` includes gaps and its `calls` includes calls outside your filter. Use `matching` for the number that fit.

Keep the same order and filters when sending `after`. Start again without `after` on `409 other_search` or if regrouping changes the list (`410 list_expired`). For `400 bad_sort`, choose an order from the table. For `400 sort_timeout`, narrow the time range or choose `newest`.

After upgrading, start conversation lists again without an earlier `after` cursor. The viewer rejects cursors from before this change with `410 list_expired`.

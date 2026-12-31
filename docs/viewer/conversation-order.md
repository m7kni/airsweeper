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

The viewer applies your [search filters](search.md), including `call_visibility`, before ranking. Length is the sum of the audio lengths of matching calls. Duplicate receptions count once. The original counts if it matches. Otherwise a matching copy can count. Where the audio length is missing, the viewer uses the call duration or zero if neither is known. Negative lengths count as zero. Ties in length or count put the latest matching call first.

For `longest` and `shortest`, each card's `matching_seconds` gives the nonnegative audio total used to rank it. Zero is a ranked value, including when every matching length is unknown. Other orders and older viewers omit this field. Do not use the card's `seconds` as a substitute: it still gives the whole conversation span, including gaps and calls outside the filter. Use `matching` for the number of calls that fit.

Keep the same order and filters when sending `after`. Start again without `after` on `409 other_search` or if regrouping changes the list (`410 list_expired`). For `400 bad_sort`, choose an order from the table. For `400 sort_timeout`, narrow the time range or choose `newest`.

After upgrading, start conversation lists again without an earlier `after` cursor. The viewer rejects cursors from before this change with `410 list_expired`.

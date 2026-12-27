"""Resolve checked POCSAG readings without changing the underlying evidence."""

import json
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache, lru_cache
from itertools import groupby

# At 2400 bit/s successive address words are still 13.3 ms apart.
SLOT = timedelta(milliseconds=5)
# Within one narrow channel, never chain offsets across carriers.
SPAN_HZ = 5_000


def reading(item):
    return item["address"], item["function"], item.get("text")


def decisions(slot: list[dict]) -> dict:
    """Compare different readings once each, using their least repaired copy."""
    variants = {reading(item) for item in slot}
    if len(variants) < 2:
        return {}
    # A missing count is not zero. A shorter message might only have
    # won because part of its body was lost.
    counts = [item.get("corrected_bits") for item in slot]
    if (
        any(type(n) is not int or n < 0 for n in counts)
        or len({len(text or "") for _, _, text in variants}) > 1
    ):
        return dict.fromkeys(variants, "disputed")
    fewest = min(item["corrected_bits"] for item in slot)
    best = {reading(item) for item in slot if item["corrected_bits"] == fewest}
    if len(best) != 1:
        return dict.fromkeys(variants, "disputed")
    return {key: "preferred" if key in best else "alternative" for key in variants}


@dataclass
class _Window:
    start: datetime
    low: int
    high: int
    pages: list[tuple[int, dict]]


def conflicts(db) -> dict[int, str]:
    """Return only changed labels. Compare across cuts before filtering or paging."""
    rows = db.execute("""WITH pages AS (
        SELECT id,recording,utc,frequency_hz,coalesce(json_extract(fields,'$.decoded'),fields) AS page
        FROM messages WHERE protocol='pocsag' AND passed=1 AND check_kind<>'' AND encrypted=0)
        SELECT * FROM pages WHERE json_extract(page,'$.time_basis')='address'
        ORDER BY recording,json_extract(page,'$.speed'),utc,frequency_hz,id""")
    result = {}

    def checked():
        for mid, rec, utc, hz, raw in rows:
            data = json.loads(raw)
            if data.get("speed") in (512, 1200, 2400) and all(
                data.get(k) is not None for k in ("address", "function")
            ):
                yield (rec, data["speed"]), datetime.fromisoformat(utc), hz, mid, data

    def mark(window):
        if len(window.pages) > 1 and (labels := decisions([data for _, data in window.pages])):
            result.update((mid, labels[reading(data)]) for mid, data in window.pages)

    for _, rows_at_speed in groupby(checked(), key=lambda r: r[0]):
        # Each carrier has its own first address time. The query orders
        # arrivals by time, so windows expire in the order they opened.
        windows: deque[_Window] = deque()
        for _, at, hz, mid, data in rows_at_speed:
            while windows and at - windows[0].start > SLOT:
                mark(windows.popleft())
            for window in windows:
                low, high = min(window.low, hz), max(window.high, hz)
                if high - low <= SPAN_HZ:
                    window.low, window.high = low, high
                    window.pages.append((mid, data))
                    break
            else:
                windows.append(_Window(at, hz, hz, [(mid, data)]))
        for window in windows:
            mark(window)
    return result


def project(fields, passed, label):
    """Keep disputed and losing readings available for inspection without a party link."""
    data = fields.get("decoded", fields)
    if label:
        data["certainty"] = label
    if not passed or data.get("certainty") in ("alternative", "disputed"):
        fields.pop("parties", None)
    return data.get("certainty") == "alternative"


def register(db, *, feed=False):
    """Expose the replica's pager decision to SQLite queries on one read snapshot."""

    @cache
    def labels():
        # A browser feed holds only messages overlapping calls. It cannot
        # reconstruct the original competition between tunings.
        return {} if feed else conflicts(db)

    @lru_cache(maxsize=1)
    def projected(mid, passed, raw):
        # The filter, the displayed text and the fields can need the same row.
        fields = json.loads(raw)
        alternative = project(fields, passed, labels().get(mid))
        return fields, alternative

    db.create_function(
        "page_fields", 3, lambda *row: json.dumps(projected(*row)[0], ensure_ascii=False)
    )
    db.create_function("alternative", 3, lambda *row: projected(*row)[1])

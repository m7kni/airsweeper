"""Resolve checked POCSAG readings without changing the underlying evidence."""

import json
from datetime import datetime, timedelta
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


def conflicts(db) -> dict[int, str]:
    """Return only changed labels. Compare across cuts before filtering or paging."""
    rows = db.execute("""SELECT id,recording,utc,frequency_hz,json_extract(fields,'$.decoded')
        FROM messages WHERE protocol='pocsag' AND passed=1 AND check_kind<>'' AND encrypted=0
        AND json_extract(fields,'$.decoded.time_basis')='address'
        ORDER BY recording,json_extract(fields,'$.decoded.speed'),utc,frequency_hz,id""")
    result = {}

    def checked():
        for mid, rec, utc, hz, raw in rows:
            data = json.loads(raw)
            if data.get("speed") in (512, 1200, 2400) and all(
                data.get(k) is not None for k in ("address", "function")
            ):
                yield (rec, data["speed"]), datetime.fromisoformat(utc), hz, mid, data

    def resolve(window):
        # Anchor each group at its lowest frequency. Two overlapping
        # pairs are not evidence that the two outer tunings agree.
        group = []
        for row in sorted(window, key=lambda r: r[2]):
            if group and row[2] - group[0][2] > SPAN_HZ:
                mark(group)
                group = []
            group.append(row)
        mark(group)

    def mark(group):
        if len(group) > 1 and (labels := decisions([r[4] for r in group])):
            result.update((r[3], labels[reading(r[4])]) for r in group)

    for _, rows_at_speed in groupby(checked(), key=lambda r: r[0]):
        window = []
        for row in rows_at_speed:
            if window and row[1] - window[0][1] > SLOT:
                resolve(window)
                window = []
            window.append(row)
        resolve(window)
    return result


def project(fields, passed, label):
    """Keep disputed and losing readings available for inspection without a party link."""
    data = fields.get("decoded", {})
    if label:
        data["certainty"] = label
    if not passed or data.get("certainty") in ("alternative", "disputed"):
        fields.pop("parties", None)
    return data.get("certainty") == "alternative"

"""Direct evidence that two tunings heard the same burst in one recording.

ETSI TS 102 361-1 sections 4.2 and 9.1.1 define the DMR slot. ITU-R M.584-2
annex 2 defines the FLEX frame. The rejection limits below are empirical.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from .copies import CARRIER

# Compare a 40 microsecond phase step every 160 microseconds on a common
# clock. Only the narrow bank rates divide onto this grid without resampling.
GRID = 6250


@dataclass(frozen=True)
class _Check:
    start: int
    stop: int
    row: dict
    reason: str


def _check(row, rate):
    """Only the symbols actually read. Never use the coverage rounding margin."""
    if not row.get("passed") or not row.get("check") or row.get("timing") == "window":
        return None
    at = row["sample_offset"]
    data = row.get("decoded", {})
    if (
        row["decoder"] == "packet-dmr"
        and data.get("kind") == "data"
        and data.get("slot_check") == "pass"
        and data.get("crc") == "pass"
    ):
        # _bursts reads both halves, from symbol -54 to +77 relative
        # to the sync sample. A CACH or embedded LC checks other slots.
        return _Check(
            at - round(rate * 54 / 4800),
            at + round(rate * 77 / 4800),
            row,
            "Same frequency changes in a CRC-checked DMR data slot",
        )
    if (
        row["decoder"] == "packet-flex"
        and row.get("time_basis") == "frame"
        and "phase_corrected_words" in data
        and not data.get("phase_failed_words")
    ):
        # Only a wholly checked phase can corroborate a neighbouring trace.
        # Independent checked pages can survive erasures elsewhere in the phase.
        # Stay inside the phase even at the pager reader's clock tolerance.
        return _Check(
            at,
            at + round(1.82 * rate),
            row,
            "Same frequency changes in a BCH-checked FLEX frame",
        )
    return None


def _near(a, b, centre):
    return (
        0 < abs(a.centre - b.centre) < CARRIER
        and (a.centre - centre) * (b.centre - centre) >= 0
        and 8000 <= a.width <= 18000
        and 8000 <= b.width <= 18000
    )


class Neighbours:
    """Keep compact frequency traces private until the recording join."""

    def __init__(self, work):
        self.rate = work.meta.rate_hz
        self.peers = defaultdict(set)
        self.traces = {}
        self.remaining = 64 * 1024 * 1024
        self.needed = set()
        if not work.retain:
            return
        tunings = {request.tuning for request in work.requests}
        for request in work.requests:
            if request.decoder in ("packet-dmr", "packet-flex"):
                for other in tunings:
                    if _near(request.tuning, other, work.meta.centre_hz):
                        self.peers[other].add(request)
        self.needed = set(self.peers) | {r.tuning for rs in self.peers.values() for r in rs}

    def hear(self, tune, channel, first):
        """No trace on a missing or off-grid cut means no association."""
        if tune not in self.needed or channel.rate_hz not in (25_000, 50_000):
            return
        if first * GRID % self.rate:
            return
        step = channel.rate_hz // GRID
        iq = channel.iq
        if (len(iq) + step - 1) // step > self.remaining:
            return
        lead = step // 4
        phase = np.angle(iq[lead::step] * iq[:-lead:step].conj())
        # 100 Hz per unit. Compare in absolute Hz after applying the two
        # tuning offsets. Only the private pass journal may store this trace.
        trace = np.rint(phase * (250 / (2 * np.pi))).astype(np.int8)
        self.traces[tune, first] = trace
        self.remaining -= trace.nbytes

    def _part(self, tune, row, first, stop):
        origin = row["window_first"]
        trace = self.traces.get((tune, origin))
        low = -((origin - first) * GRID // self.rate)
        high = (stop - origin) * GRID // self.rate
        if trace is None or low < 0 or high > len(trace) or high - low < 24:
            return None
        return trace[low:high].astype(float) * 100

    def _match(self, tune, item, peer, check):
        start = item["sample_offset"]
        length = item["length_samples"]
        first = max(start, check.start)
        stop = min(start + length, check.stop)
        if (stop - first) * 5 < 4 * length:
            return None
        a = self._part(tune, item, first, stop)
        b = self._part(peer, check.row, first, stop)
        if a is None or b is None:
            return None
        a += tune.centre - peer.centre
        # Flat carriers, noise and energy from the edge of a wider filter
        # can be common to both cuts. Demand modulation about the checked
        # carrier as well as agreement in the frequency changes.
        dmr = check.row["mode"] == "dmr"
        if abs(b.mean()) > 1500 or not 850 < b.std() < (2400 if dmr else 5400):
            return None
        error = a - b
        agreement = 1 - float(error @ error) / (2 * len(b) * float(b.var()))
        if agreement < 0.90:
            return None
        return {
            "protocol": check.row["mode"],
            "certainty": "likely",
            "reason": check.reason,
            "frequency_hz": peer.centre,
            "sample_offset": check.row["sample_offset"],
            "first_sample": first,
            "overlap_samples": stop - first,
            "agreement": round(agreement, 4),
        }

    def join(self, rows):
        """Only final, retained checks can explain a burst. A link cannot explain another."""
        if not self.peers:
            return
        by_reader = defaultdict(list)
        for (request, _), result in rows.items():
            if request.decoder not in ("packet-dmr", "packet-flex"):
                continue
            for kind, row in result.output:
                if kind == "messages" and (check := _check(row, self.rate)):
                    by_reader[request].append(check)
        for checks in by_reader.values():
            checks.sort(key=lambda c: c.start)
        for (request, _), result in rows.items():
            tune = request.tuning
            if tune not in self.peers:
                continue
            for kind, item in result.output:
                if (
                    kind != "observations"
                    or item.get("mode") != "unknown"
                    or item.get("timing") != "energy"
                ):
                    continue
                matches = []
                start = item["sample_offset"]
                for reader in self.peers[tune]:
                    checks = by_reader[reader]
                    # Each packet reader has a fixed checked extent. Binary
                    # search by stop avoids scanning a long control channel.
                    i = bisect_left(checks, start + 1, key=lambda c: c.stop)
                    while i < len(checks) and checks[i].start < start + item["length_samples"]:
                        if link := self._match(tune, item, reader.tuning, checks[i]):
                            matches.append(link)
                        i += 1
                if len({m["protocol"] for m in matches}) != 1:
                    continue
                # Two separate carrier centres must never be joined by a middle tuning.
                frequencies = [m["frequency_hz"] for m in matches]
                if max(frequencies) - min(frequencies) < CARRIER:
                    item["facts"]["association"] = min(
                        matches,
                        key=lambda m: (-m["agreement"], m["frequency_hz"], m["sample_offset"]),
                    )

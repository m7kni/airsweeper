"""Match checked public control words to clear voice events during a local rebuild.

Use the decoded fields from ETSI TS 102 361-4 group voice grants, TIA-102.AABC
TSBK group voice grants and updates, and MPT 1327 section 5.4 GTC. A map names
one system per control frequency and protocol. Never guess a frequency from a
logical channel, or mistake a DMR control slot for the granted traffic slot.
"""

import json
from bisect import bisect_left
from collections import deque
from datetime import datetime, timedelta
from itertools import pairwise

from airsweeper.listen_mpt import _user_ident

# A conservative association window, not a network call timer. A new transmission
# needs a fresh grant, even when the previous conversation is still open.
_WINDOW = timedelta(seconds=2)
_OFFSET_HZ = 2000
# The carrier can rise during the system word before the GTC. Allow one
# 64-bit word at 1200 bit/s plus a 20 ms squelch frame, rounded up.
_MPT_LEAD = timedelta(milliseconds=80)
_MODES = {"dmr-data": "dmr", "p25-data": "p25", "mpt": "nfm"}


def _positive(value):
    return type(value) is int and value > 0


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key in channel map")
    return obj


def read_plans(path):
    """Validate the private JSON map before creating an export or regrouping calls."""
    items = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if not isinstance(items, list) or not items:
        raise ValueError("expected a list of channel maps")
    plans = {}
    frequencies = set()
    for item in items:
        if not isinstance(item, dict) or item.keys() != {
            "protocol",
            "control_hz",
            "system_id",
            "channels",
        }:
            raise ValueError("expected a channel map")
        protocol, hz, name = item["protocol"], item["control_hz"], item["system_id"]
        channels = item["channels"]
        if (
            not isinstance(protocol, str)
            or protocol not in _MODES
            or not _positive(hz)
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(channels, dict)
            or not channels
            or (protocol, hz) in plans
        ):
            raise ValueError("invalid or ambiguous channel map")
        for number, frequency in channels.items():
            if (
                not number.isdecimal()
                or str(int(number)) != number
                or not _positive(frequency)
                or frequency == hz
            ):
                raise ValueError("expected a logical channel and traffic frequency")
        if len(set(channels.values())) != len(channels):
            raise ValueError("ambiguous channel spacing")
        frequencies.update(channels.values())
        frequencies.add(hz)
        plans[protocol, hz] = name, channels
    ordered = sorted(frequencies)
    if any(b - a <= 2 * _OFFSET_HZ for a, b in pairwise(ordered)):
        raise ValueError("channel spacing must exceed 4000 Hz")
    return plans, ordered


def _nominal(frequencies, hz):
    """Disjoint tolerance bands leave at most one planned frequency in range."""
    index = bisect_left(frequencies, hz - _OFFSET_HZ)
    if index < len(frequencies) and frequencies[index] <= hz + _OFFSET_HZ:
        return frequencies[index]
    return None


def _assignments(protocol, fields):
    """Yield channel, traffic slot, audience and sender. None blocks a stale assignment."""
    op = fields.get("opcode")
    kind = fields.get("type")
    if protocol == "dmr-data" and kind in ("CSBK", "MBC header"):
        if fields.get("feature_set") != 0 or op not in range(48, 57):
            return
        channel = fields.get("absolute_channel", fields.get("channel"))
        slot = fields.get("grant_slot")
        target = fields.get("destination")
        voice = op in (49, 50) and fields.get("group") is True
        if slot in (1, 2):
            yield (
                channel,
                slot,
                target if voice and _positive(target) else None,
                fields.get("source"),
            )
    elif protocol == "p25-data" and kind == "tsbk":
        manufacturer = fields.get("manufacturer")
        allowed = {0: (0, 2, 3, 4), 0x90: (2, 3)}.get(manufacturer)
        if allowed is None or op not in allowed:
            return
        grants = fields.get("grants")
        if grants is None:
            grants = [fields]
        elif not isinstance(grants, list):
            return
        for grant in grants:
            if not isinstance(grant, dict):
                continue
            target = grant.get("talkgroup")
            voice = op != 4 and not fields.get("packet_mode")
            yield (
                grant.get("channel"),
                None,
                target if voice and _positive(target) else None,
                grant.get("source", fields.get("source")),
            )
    elif protocol == "mpt" and kind == "GTC" and fields.get("variant") == "control":
        # Ordinary addresses do not distinguish groups from radios. Only follow
        # the same two parties in either direction within the same prefix.
        a, b, prefix = fields.get("ident1"), fields.get("ident2"), fields.get("prefix")
        pair = None
        if (
            fields.get("data_call") is False
            and type(prefix) is int
            and 0 <= prefix < 128
            and type(fields.get("control_system")) in (int, type(None))
            and _positive(a)
            and _positive(b)
            and _user_ident(a)
            and _user_ident(b)
        ):
            pair = (fields.get("control_system"), prefix, min(a, b), max(a, b))
        yield fields.get("channel"), None, pair, None


def _controls(db, plans, frequencies):
    rows = db.execute("""SELECT utc,frequency_hz,protocol,fields FROM messages
        WHERE passed=1 AND encrypted=0 AND check_kind!='' AND protocol IN ('dmr','p25-data','mpt')
        ORDER BY utc,event_key""")
    for stamp, hz, mode, raw in rows:
        protocol = "dmr-data" if mode == "dmr" else mode
        plan = plans.get((protocol, _nominal(frequencies, hz)))
        if not plan:
            continue
        name, channels = plan
        fields = json.loads(raw)
        data = fields.get("decoded", fields)
        if not isinstance(data, dict):
            continue
        for number, slot, audience, source in _assignments(protocol, data):
            if type(number) is int and (frequency := channels.get(str(number))):
                yield (
                    datetime.fromisoformat(stamp),
                    (_MODES[protocol], frequency, slot),
                    name,
                    audience,
                    source if _positive(source) else None,
                )


class Grants:
    """Consume controls once alongside UTC-ordered calls, retaining only recent grants."""

    def __init__(self, db, plans, output):
        controls, self.frequencies = plans
        self.controls = _controls(db, controls, self.frequencies)
        self.next = next(self.controls, None)
        self.active = deque()
        self.output = output

    def match(self, start, mode, hz, slot, src, dst, fields):
        """Return a routing hint only when every recent assignment agrees."""
        hz = _nominal(self.frequencies, hz)
        if hz is None:
            return None
        onset = latest = start
        if mode == "nfm" and fields.get("onset_utc"):
            # The stored clip starts up to four frames before carrier detection.
            onset = datetime.fromisoformat(fields["onset_utc"])
            if not start <= onset <= start + timedelta(milliseconds=80):
                return None
            latest = onset + _MPT_LEAD
        while self.next and self.next[0] <= latest:
            if start - self.next[0] < _WINDOW:
                self.active.append(self.next)
            self.next = next(self.controls, None)
        while self.active and start - self.active[0][0] >= _WINDOW:
            self.active.popleft()
        # Calls arrive in clip order. A previous lookahead can include future
        # grants for this call. Count agreeing raster copies as one assignment.
        assignments = {
            (system, audience, sender)
            for stamp, tuning, system, audience, sender in self.active
            if tuning == (mode, hz, slot) and onset - _WINDOW < stamp <= latest
        }
        match = None
        for system, audience, sender in assignments:
            if audience is None or (match and match != (system, audience)):
                return None
            if mode != "nfm":
                if fields.get("group") is False or dst != str(audience):
                    return None
                if fields.get("talkgroup") is not None and str(fields["talkgroup"]) != dst:
                    return None
                if sender is not None:
                    if src and src != str(sender):
                        return None
                    src = str(sender)
            match = system, audience
        return match

    def emit(self, group):
        """Use the actual conversation key, not a reusable group or radio address."""
        for part in group:
            if part.grant_system is not None:
                link = {
                    "event_key": part.key,
                    "system_id": part.grant_system,
                    "call_id": group[0].key,
                }
                print(json.dumps(link), file=self.output)

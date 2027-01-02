"""Onset ownership for explicit time and DGPS beacon harvest requests."""

import hashlib
from datetime import UTC
from itertools import pairwise

import numpy as np

from airsweeper import listen_fields
from airsweeper.channel import Channel
from airsweeper.listen_devices import BEACON_CONTEXT, BEACON_SEAM_S
from airsweeper.sigmf import Meta

from . import checkpoint
from .events import LongPacketJoin, packet_events


class ClockJoin(LongPacketJoin):
    """Keep bounded context for ordinary clock minute reports."""

    HISTORY_SECONDS = BEACON_CONTEXT["msf60"][0]

    def __init__(self):
        super().__init__()
        self.last_onset = -1

    def packets(
        self, meta: Meta, channel: Channel, decoder: str, retain: bool, extra: Channel | None
    ):
        mode = decoder[7:]
        rate, size = channel.rate_hz, channel.iq.size
        prefix = self.prefix.size
        limit = size + BEACON_CONTEXT[mode][1] * rate
        extended = channel.iq if extra is None else extra.iq[:limit]
        start = round(channel.times[0].start * rate) - prefix
        length = prefix + extended.size
        # The harvest bank operates in stored samples. Missing samples have
        # no placeholders in IQ, so split at the sidecar's loss boundaries.
        offsets = (round(at * rate / meta.rate_hz) - start for at, _ in meta.gaps)
        breaks = tuple(sorted({offset for offset in offsets if 0 < offset < length}))

        def run():
            iq = np.concatenate((self.prefix, extended)) if prefix else extended
            from airsweeper.detectors.base import Context

            context = Context(meta.centre_hz, meta.rate_hz, meta.seconds)
            raw = []
            for left, right in pairwise((0, *breaks, length)):
                # Do not inspect a segment with no onset owned by this cut.
                if right <= prefix + self.owned or left >= prefix + size:
                    continue
                for delay, check, fields in listen_fields.packets(
                    iq[left:right], rate, mode, context=context
                ):
                    at = left + round(delay * rate) - prefix
                    if self.owned <= at < size:
                        raw.append((at / rate, check, fields))
            return packet_events(meta, channel, decoder, retain, raw), None

        guard = hashlib.sha256(memoryview(self.prefix).cast("B")).hexdigest() if prefix else None
        key = ("packet", decoder, retain, self.owned, guard, breaks)
        rows, counts = checkpoint.capture(channel, key, run, extra=extra)
        out = []
        for event in rows:
            row = event[1]
            at = row["sample_offset"]
            if self.last_onset >= 0 and at - self.last_onset <= BEACON_SEAM_S * meta.rate_hz:
                continue
            self.last_onset = at
            row["utc"] = meta.utc_at(at).astimezone(UTC).isoformat()
            out.append(event)
        return out, counts


class DgpsJoin(ClockJoin):
    """Use the same ownership rules, with shorter history for RTCM."""

    HISTORY_SECONDS = BEACON_CONTEXT["dgps"][0]

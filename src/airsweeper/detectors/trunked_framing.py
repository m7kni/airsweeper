"""Measure clear TETRAPOL and ProVoice synchronisation, not traffic contents.

The TETRAPOL method follows the offline framing reader: four phase hypotheses
on a smoothed FM discriminator, both polarities, and the 7-bit sync at a
160-bit interval (TETRAPOL PAS 0001-2). The ProVoice sign and word checks follow
DSD-FME's `dsd_frame_sync.c` and `dsd.h` at 9,600 symbols/s. The shortened
conventional ProVoice marker is deliberately not used.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from math import gcd
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import uniform_filter1d
from scipy.signal import resample_poly

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count

_SPS = 4
_TETRAPOL_RATE = 8_000
_TETRAPOL_FRAME = 160
_TETRAPOL_SYNC = re.compile(rb"(?=\x01\x00\x01\x00\x00\x01\x01)")
_TETRAPOL_MIN = 6
_PROVOICE_RATE = 9_600
_PROVOICE_MIN = 2
_FLIP = bytes.maketrans(b"\x00\x01", b"\x01\x00")


def _word(value: int) -> bytes:
    return np.unpackbits(np.frombuffer(value.to_bytes(4, "big"), np.uint8)).tobytes()


_PROVOICE_SYNC = re.compile(b"|".join(_word(word) for word in (0xA8EDCCCC, 0x6B27CADC)))


def _streams(channel: Channel, baud: int) -> Iterable[bytes]:
    """Discriminate overlapping windows, never joining sync across recording gaps."""
    rate = channel.rate_hz
    if rate < baud * 2:
        return
    target = baud * _SPS
    divisor = gcd(rate, target)
    # Keep the two-second observation window and scan each retained piece. The
    # one-second overlap lets framing straddle a window edge with at most two
    # passes over any sample. Neither resampling nor matching crosses a gap.
    for piece in channel.pieces:
        for start in range(piece.start, piece.stop, rate):
            stop = min(start + 2 * rate, piece.stop)
            iq = channel.iq[start:stop]
            if iq.size < 2:
                break
            samples = resample_poly(iq, target // divisor, rate // divisor)
            phase = np.angle(samples[1:] * samples[:-1].conj())
            track = uniform_filter1d(phase, _SPS)
            active = channel.active[start:stop]
            positions = np.arange(samples.size) * active.size // samples.size
            on = active[np.minimum(positions, active.size - 1)]
            on = on[:-1] & on[1:]
            edges = np.flatnonzero(np.diff(np.concatenate(([0], on.view(np.int8), [0]))))
            if edges.size:
                for begin, end in edges.reshape(-1, 2).tolist():
                    track[begin:end] -= np.median(track[begin:end])
            else:
                track -= np.median(track)
            for offset in range(_SPS):
                signs = (track[offset::_SPS] > 0).astype(np.uint8).tobytes()
                yield signs
                yield signs.translate(_FLIP)
            if stop == piece.stop:
                break


def _tetrapol_framed(bits: bytes) -> bool:
    """Require six consecutive markers at the same phase, not a modulo histogram.

    The offline reader paired its framing check with a CRC from an external
    frame decoder. Here, require a longer run and report only measured timing.
    """
    span = (_TETRAPOL_MIN - 1) * _TETRAPOL_FRAME
    if len(bits) <= span:
        return False
    hits: NDArray[np.bool_] = np.zeros(len(bits), dtype=bool)
    hits[[m.start() for m in _TETRAPOL_SYNC.finditer(bits)]] = True
    ends = hits[span:].copy()
    for offset in range(0, span, _TETRAPOL_FRAME):
        ends &= hits[offset : offset + ends.size]
    return bool(ends.any())


class Tetrapol:
    name = "tetrapol"
    version = 3
    scope: Literal["channel"] = "channel"
    types = ("tetrapol",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"frame_ms": Fact("ms", 20, 20)}

    def wants(self, candidate: Candidate) -> bool:
        return 4_000 <= candidate.width_hz <= 16_000 and candidate.longest_s >= 0.1

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        if any(_tetrapol_framed(bits) for bits in _streams(subject, _TETRAPOL_RATE)):
            yield Evidence("tetrapol", Certainty.MEASURED, facts={"frame_ms": 20})


class ProVoice:
    name = "provoice"
    version = 3
    scope: Literal["channel"] = "channel"
    types = ("provoice",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"syncs": Fact(low=_PROVOICE_MIN, high=1_000)}

    def wants(self, candidate: Candidate) -> bool:
        return 5_000 <= candidate.width_hz <= 19_000 and candidate.longest_s >= 0.05

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        # Require the syncs in one window; overlapping windows can see the same word.
        count = max(
            (
                sum(1 for _ in _PROVOICE_SYNC.finditer(bits))
                for bits in _streams(subject, _PROVOICE_RATE)
            ),
            default=0,
        )
        if count >= _PROVOICE_MIN:
            yield Evidence(
                "provoice",
                Certainty.MEASURED,
                score_count(count, _PROVOICE_MIN),
                {"syncs": count, "carries": "voice"},
            )


DETECTORS = (Tetrapol(), ProVoice())

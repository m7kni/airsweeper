"""Mains energy device link, from the supplied binary FSK frame specification.

No published standard assumed. The 32 MHz clock divided by 417 gives the
symbol rate. A higher tone is one. The length excludes itself and the CRC.
"""

from __future__ import annotations

import binascii
import math
from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, FactValue

BAUD = 32_000_000 / 417
_PHASES = 4
_PREFIX = np.unpackbits(np.frombuffer(bytes.fromhex("55555569817e96"), dtype=np.uint8)).tobytes()
_TYPES = {30: "short", 34: "medium", 61: "long"}
_VOLTAGE = Fact("V", 90, 265)
_FREQUENCY = Fact("Hz", 45, 65)


def _certainty(context: Context) -> Certainty:
    # Under independent fair noise bits, each alignment needs 24 preamble,
    # 32 sync and 16 check bits, plus one of three lengths in eight bits.
    # Union bound, not assuming independent trials. Charge the entire recording
    # at every integer Hz of tuning, all phases and double for window overlap.
    trials = 2 * context.rate_hz * _PHASES * math.ceil(context.seconds * BAUD)
    if 0 < trials * len(_TYPES) * 1_000_000 < 2**80:
        return Certainty.DECODED
    return Certainty.MEASURED


def _facts(frame: bytes) -> dict[str, FactValue]:
    # Index zero is the length. Only undo the counting mask on declared fields.
    def word(i: int) -> int:
        return (frame[i] ^ (0x7F - i)) + ((frame[i + 1] ^ (0x7E - i)) << 8)

    length = frame[0]
    result: dict[str, FactValue] = {"frame_type": _TYPES[length]}
    if length == 30:
        voltage = word(26) / 10
        if _VOLTAGE.allows(voltage):
            result["voltage_v"] = voltage
    elif length == 61:
        for n, offset in enumerate((36, 38, 40), 1):
            voltage = word(offset) / 10
            if _VOLTAGE.allows(voltage):
                result[f"voltage_{n}_v"] = voltage
        frequency = word(42) / 100
        if _FREQUENCY.allows(frequency):
            result["frequency_hz"] = frequency
    return result


def _frame(x: NDArray[np.complex64], rate: int) -> bytes | None:
    if rate < 200_000 or len(x) < 320 * rate / BAUD:
        return None
    # Integrate successive phase increments over disjoint symbol intervals.
    # Slice once per timing hypothesis, without inverting or repairing bits.
    angles = np.angle(x[1:] * x[:-1].conj())
    integral = np.r_[0, np.cumsum(angles, dtype=np.float64)]
    step = rate / BAUD
    edges = np.arange(0, len(integral) - 0.5, step / _PHASES).round().astype(np.intp)
    for phase in range(_PHASES):
        symbols = np.diff(integral[edges[phase::_PHASES]])
        bits = (symbols > 0).tobytes()
        start = bits.find(_PREFIX)
        while start >= 0:
            first = start + len(_PREFIX)
            # No trailing partial octet may be zero-filled by packbits.
            available = min(64, (len(bits) - first) // 8)
            wire = np.packbits(symbols[first : first + 8 * available] > 0).tobytes()
            if wire and wire[0] in _TYPES and available >= wire[0] + 3:
                end = wire[0] + 1
                check = binascii.crc_hqx(wire[:end], 0x1D0F) ^ 0xFFFF
                stop = first + 8 * (end + 2)
                # Silence also slices as zero. Require actual excursions at both
                # ends and reject gaps, even if the missing bits would be zeros.
                complete = (
                    abs(symbols[start]) > np.pi / 2
                    and abs(symbols[stop - 1]) > np.pi / 2
                    and np.all(symbols[start:stop] != 0)
                )
                if complete and check.to_bytes(2, "big") == wire[end : end + 2]:
                    return wire[:end]
            start = bits.find(_PREFIX, start + 1)
    return None


class MainsEnergy:
    name = "mains-energy"
    version = 1
    types = ("mains-energy",)
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {
        "frame_type": Fact(words=frozenset(_TYPES.values())),
        "voltage_v": _VOLTAGE,
        "voltage_1_v": _VOLTAGE,
        "voltage_2_v": _VOLTAGE,
        "voltage_3_v": _VOLTAGE,
        "frequency_hz": _FREQUENCY,
    }

    def wants(self, candidate: Candidate) -> bool:
        return 60_000 <= candidate.width_hz <= 260_000 and candidate.on_air_s >= 0.004

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        for piece in subject.pieces:
            frame = _frame(subject.iq[piece], subject.rate_hz)
            if frame:
                certainty = _certainty(context)
                facts = _facts(frame) if certainty == Certainty.DECODED else {}
                yield Evidence(self.types[0], certainty, 1.0, facts)
                return


DETECTORS = (MainsEnergy(),)

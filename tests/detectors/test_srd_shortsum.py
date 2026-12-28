"""Check sweep certainty with invented short-range bursts."""

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.srd import ShortRange
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import srd
from airsweeper.synth.base import IQ


def _read(rate: int, *bursts: IQ) -> list:
    iq = np.concatenate([np.pad(burst, rate // 100) for burst in bursts])
    seconds = len(iq) / rate
    spans = (Span(0, seconds),)
    candidate = Candidate(0, -67_500, 67_500, 0, 20, -30, 1, spans)
    channel = Channel(candidate, rate, iq, spans, 0.0001)
    return list(ShortRange().examine(channel, Context(0, rate, seconds)))


@pytest.mark.parametrize("byte", [0, 128, 255])
def test_constant_payload_is_not_a_packet(byte: int) -> None:
    bits = srd._bits([0xAA] * 3 + [0x2D, 0xD4] + [byte] * 11 + [11 * byte % 256])
    burst = srd.gfsk(bits, 160, 384_000, 63_500, 0)
    assert not any(hit.type == "paired-2400" for hit in _read(384_000, burst))


def test_short_sum_needs_distinct_frames() -> None:
    rng = np.random.default_rng(42)
    first, second = srd.paired_slow(rng), srd.paired_slow(rng)
    for bursts, level in [
        ((first,), Certainty.MEASURED),
        ((first, first), Certainty.MEASURED),
        ((first, second), Certainty.DECODED),
    ]:
        (hit,) = _read(384_000, *bursts)
        assert hit.type == "paired-2400"
        assert hit.certainty == level
        assert hit.facts["frames"] == len(bursts)


@pytest.mark.parametrize("overlap", [False, True])
def test_short_sum_back_to_back_frames(overlap: bool) -> None:
    # The first sum can double as the first octet of the next preamble.
    lead = [0xAA] * 3 + [0x2D, 0xD4]
    first = [*range(10), 125]
    second = list(range(11))
    stream = lead + first + [sum(first)] + lead[int(overlap) :] + second + [sum(second)]
    burst = srd.gfsk(srd._bits(stream), 160, 384_000, 63_500, 0)
    (hit,) = _read(384_000, burst)
    assert hit.type == "paired-2400"
    assert hit.certainty == (Certainty.MEASURED if overlap else Certainty.DECODED)


def test_unchecked_frames_need_a_repeat_of_the_same_type() -> None:
    rng = np.random.default_rng(17)
    command = srd.zwave_burst(rng, "R3", bad_check=True)
    command = command[: np.flatnonzero(command == 0)[0]]  # omit the acknowledgement
    other = srd.x3d_burst(rng, (1,))
    other[-1000:-940] = other[-1000:-940].conj()
    assert not any(hit.type in {"zwave", "x3d"} for hit in _read(800_000, command, other))
    (hit,) = _read(800_000, command, other, other)
    assert hit.type == "x3d" and hit.certainty == Certainty.MEASURED
    assert hit.facts["frames"] == 2

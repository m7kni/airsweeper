"""One invented frame layout through both readers. No capture or payload is kept."""

import numpy as np
import pytest

from airsweeper import listen_pulses
from airsweeper.channel import Channel
from airsweeper.detectors import burst_formats
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.packet_spec import parse_packet_spec
from airsweeper.synth.burst_formats import framed
from airsweeper.synth.pulses import fsk
from airsweeper.synth.scene import mix

SPEC = """
version = 1
format = "2-fsk-length-u8"
baud = 30000
deviation_hz = [14000, 26000]
max_offset_hz = 8000
burst_symbols = [265, 340]
preamble_symbols = [58, 70]
missed_transitions = 2
sync = "0abc"
lengths = [25, 28]
tail_tolerance_bits = 5
"""


@pytest.mark.parametrize(
    "invalid",
    [
        "version = true",
        "format = 'ook'",
        "baud = 0",
        "deviation_hz = [15000, 10000]",
        "max_offset_hz = 1.5",
        "burst_symbols = [265, 300]",
        "preamble_symbols = [60]",
        "missed_transitions = 58",
        "sync = 'abc'",
        "sync = 'gggg'",
        "lengths = []",
        "lengths = [256]",
        "tail_tolerance_bits = 8",
        "certainty = 'decoded'",
        "crc = 'unchecked'",
        "facts = ['address']",
    ],
)
def test_reject_unsupported_or_inconsistent_rules(invalid: str) -> None:
    key = invalid.split()[0]
    lines = [line for line in SPEC.splitlines() if not line.startswith(key + " =")]
    with pytest.raises(ValueError, match=key):
        parse_packet_spec("\n".join([*lines, invalid]))


def test_missing_sync_is_not_a_wildcard() -> None:
    with pytest.raises(ValueError, match="sync"):
        parse_packet_spec(SPEC.replace('sync = "0abc"', ""))


def test_readers_use_same_local_spec(tmp_path, monkeypatch) -> None:
    path = tmp_path / "test.toml"
    path.write_text(SPEC, encoding="utf-8")
    spec = parse_packet_spec(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(burst_formats, "LENGTH_FSK", spec)
    rate = 240000
    spans = (Span(0, 1),)
    candidate = Candidate(0, -37500, 37500, 0, 20, -30, 1, spans)
    for sync, extra in [(0x0ABC, 0), (0x0ABD, 0), (0x0ABC, 2)]:
        iq = framed(np.random.default_rng(19), 1, sync=sync, extra=extra)
        channel = Channel(candidate, rate, iq, spans, 0.0001)
        hits = list(burst_formats.BurstFormats().examine(channel, Context(0, rate, 1)))
        rows = list(listen_pulses.read(iq, rate, "fsk-30000"))
        if sync != 0x0ABC or extra:
            assert not hits and not rows
            continue
        assert [(hit.type, hit.certainty) for hit in hits] == [
            ("fsk-length-30k", Certainty.MEASURED)
        ]
        assert not hits[0].facts and not hits[0].content
        assert rows
        for _, check, row in rows:
            assert check is None
            assert row == {
                "modulation": "2-FSK",
                "symbol_rate": 30000,
                "sync": "0ABC",
                "length": row["length"],
                "offset_hz": row["offset_hz"],
                "certainty": "measured",
            }
            assert row["length"] in (25, 28)
            assert abs(row["offset_hz"]) < 8000


def _read_both(iq, expected):
    rate = 240000
    duration = len(iq) / rate
    spans = (Span(0, duration),)
    candidate = Candidate(0, -37500, 37500, 0, 20, -30, duration, spans)
    channel = Channel(candidate, rate, iq.astype(np.complex64), spans, 0.0001)
    hits = list(burst_formats.BurstFormats().examine(channel, Context(0, rate, duration)))
    rows = list(listen_pulses.read(iq, rate, "fsk-30000"))
    assert [hit.type for hit in hits] == (["fsk-length-30k"] if expected else [])
    for hit in hits:
        assert hit.certainty == Certainty.MEASURED and not hit.facts and not hit.content
    assert [row["length"] for _, _, row in rows] == expected
    for _, check, row in rows:
        assert check is None and row["certainty"] == "measured"
        assert set(row) == {"modulation", "symbol_rate", "sync", "length", "offset_hz", "certainty"}


@pytest.mark.parametrize(
    ("length", "options"),
    [
        (25, {"flip": 8}),  # first covered bit
        (25, {"flip": -9}),  # last covered bit
        (25, {"flip": -1}),  # check itself
        (25, {"truncate": 5}),  # within the framing tolerance but incomplete
        (28, {}),  # actual size 25
        (26, {"size": 26}),  # consistent but not permitted
    ],
)
def test_checked_readers_reject_damaged_or_wrong_length(length, options):
    iq, _ = fsk(np.random.default_rng(15), length, **options)
    _read_both(iq, [])


def test_checked_readers_measure_repeats_and_distinct_packets_separately():
    rng = np.random.default_rng(17)
    first, _ = fsk(rng, 25, flip=0)  # the octet after length is outside the check
    second, _ = fsk(rng, 28, size=28)
    _read_both(np.tile(first, 3), [25, 25, 25])
    _read_both(np.concatenate([first, second]), [25, 28])


@pytest.mark.parametrize("seed", range(16))
def test_checked_readers_noise(seed):
    # Keep the whole four-second channel, including both readers' window overlaps.
    _read_both(mix([], 0, 240000, 4, np.random.default_rng(seed)), [])


def test_checked_readers_across_windows():
    rng = np.random.default_rng(40)
    iq = mix([], 0, 240000, 4, rng)
    # Centre one burst on a window boundary and put the other in the last window.
    # Listening should not report the overlapping burst twice.
    for centre, size in [(240000, 25), (840000, 28)]:
        packet, _ = fsk(rng, size, size=size)
        start = centre - len(packet) // 2
        iq[start : start + len(packet)] += packet
    _read_both(iq, [25, 28])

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

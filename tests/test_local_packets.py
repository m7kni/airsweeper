"""Invented centred clips through both offline packet commands and the production readers."""

import json

import numpy as np
import pytest

from airsweeper import cli, listen_pulses, listen_sensors
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.burst_formats import BurstFormats
from airsweeper.detectors.fast_pair import FastPair
from airsweeper.detectors.srd import ShortRange
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import fast_pair, srd
from airsweeper.synth.base import bits_of, crc, gfsk
from airsweeper.synth.burst_formats import ppm
from airsweeper.synth.scene import mix, write_scene

FSK = """
version = 2
format = "2-fsk"
baud = 30000
deviation_hz = [12000, 27000]
max_offset_hz = 9000
burst_symbols = [100, 330]
preamble_symbols = [58, 70]
missed_transitions = 2
sync = "0ABC"
facts = ["symbol_rate", "octets"]
"""

PULSE = """
version = 2
format = "ppm"
bits = 24
repeats = 3
high = 240
short = 280
long = 640
separator = 1820
tolerance = 80
"""

HEADER = """
version = 2
format = "coherent-header"
rates = [76800]
tolerance = 0.003
preamble = 24
octets = 4
repeat_errors = 3
"""


@pytest.fixture
def run(tmp_path, capsys):
    def both(text, iq, rate):
        rule = tmp_path / "rule.toml"
        rule.write_text(text)
        write_scene(tmp_path, "burst", iq, 440000000, rate)
        reports = []
        for command in ("analyse", "listen"):
            assert cli.main([command, "packet", str(rule), str(tmp_path / "burst.sigmf-meta")]) == 0
            reports.append(json.loads(capsys.readouterr().out))
        assert reports[0] == reports[1]
        return reports[0]

    return both


def sweep(detector, iq, rate, width):
    seconds = len(iq) / rate
    spans = (Span(0, seconds),)
    candidate = Candidate(0, -width // 2, width // 2, 0, 20, -30, seconds, spans)
    channel = Channel(candidate, rate, iq, spans, 0.0001)
    return list(detector.examine(channel, Context(0, rate, seconds)))


def test_pulse_repeats(run):
    iq = ppm(np.random.default_rng(22), 0.5, size=24, copies=3)
    assert run(PULSE, iq, 100000) == {
        "certainty": "MEASURED",
        "bursts": 1,
        "trials": 0,
        "matches": 0,
    }
    assert run(PULSE.replace("repeats = 3", "repeats = 4"), iq, 100000)["certainty"] == "UNKNOWN"
    [hit] = sweep(BurstFormats(), iq, 100000, 10000)
    [(_, check, facts)] = listen_pulses.read(iq, 100000, "repeated-ppm")
    assert hit.type == "ppm-24" and hit.certainty == Certainty.MEASURED
    assert check is None and facts["partial_decode"]["reason"] == "repeat_only"
    decoded = facts["decoded"]
    assert (decoded["row_bits"], decoded["minimum_copies"]) == (24, 3)
    assert len(bytes.fromhex(decoded["frame_hex"])) == 3


@pytest.mark.parametrize(
    ("second_row", "expected"),
    [("complete", "MEASURED"), ("incomplete", "UNKNOWN"), ("corrupted", "UNKNOWN")],
)
def test_sufficient_short_train(run, second_row, expected):
    rule = PULSE.replace("bits = 24", "bits = 8").replace("repeats = 3", "repeats = 2")
    rate = 100_000
    # At 100 kS/s the rule's durations are exact multiples of one sample.
    pulse = np.ones(24, np.complex64)
    gaps = (28, 64, 28, 64, 64, 28, 28, 64)

    def row(low_runs):
        parts = [pulse]
        for gap in low_runs:
            parts.extend((np.zeros(gap, np.complex64), pulse))
        return np.concatenate(parts)

    first = row(gaps)
    second = first
    if second_row == "incomplete":
        second = second[: -pulse.size]  # Missing the final stop pulse.
    elif second_row == "corrupted":
        second = row((64, *gaps[1:]))  # One valid gap flipped, so the rows disagree.
    train = np.concatenate((first, np.zeros(182, np.complex64), second))
    iq = np.zeros(rate // 50, np.complex64)  # 20 ms, with quiet on each side.
    iq[200 : 200 + train.size] = train

    report = run(rule, iq, rate)
    assert report["certainty"] == expected
    assert report["bursts"] == (1 if expected == "MEASURED" else 0)


@pytest.mark.parametrize("unique", [False, True])
def test_coherent_header(run, unique):
    iq = fast_pair.bursts(np.random.default_rng(61), 0.55, unique=unique)
    report = run(HEADER, iq, 614400)
    assert report["certainty"] == ("UNKNOWN" if unique else "MEASURED")
    assert report["matches"] == 0 and "facts" not in report
    hits = sweep(FastPair(), iq, 614400, 160000)
    assert [(h.type, h.certainty) for h in hits] == (
        [] if unique else [("repeated-fsk-header", Certainty.MEASURED)]
    )


@pytest.mark.parametrize(
    ("second_header", "expected"),
    [("complete", "MEASURED"), ("incomplete", "UNKNOWN"), ("different", "UNKNOWN")],
)
def test_coherent_header_long_bursts(run, second_header, expected):
    rule = """
version = 2
format = "coherent-header"
rates = [20000]
tolerance = 0.003
preamble = 128
octets = 32
repeat_errors = 3
"""
    rate, baud = 200_000, 20_000
    sps = rate // baud
    prefix = np.tile(np.array([0, 1], np.uint8), 64)
    header = np.random.default_rng(61).integers(0, 2, 256, dtype=np.uint8)
    header[-8:] = 0  # The short copy must not match merely by filling in zeros.
    other = header.copy()
    if second_header == "incomplete":
        other = other[:-8]
    elif second_header == "different":
        other[:32] ^= 1

    iq = np.zeros(rate // 10, np.complex64)
    # Each full burst lasts 19.2 ms. Leave quiet before, between and after them.
    for start, word in ((rate // 100, header), (rate // 20, other)):
        wave = gfsk(np.r_[prefix, word], sps, rate, baud / 2, 0)
        iq[start : start + wave.size] = wave

    report = run(rule, iq, rate)
    assert report["certainty"] == expected
    assert report["bursts"] == (1 if expected == "MEASURED" else 0)
    assert report["trials"] == report["matches"] == 0 and "facts" not in report


def test_telemetry_private_counter():
    rate = 387240
    iq = np.zeros(rate * 4, np.complex64)
    rng = np.random.default_rng(31)
    for start, sequence in [(rate // 20, 7), (round(3.588 * rate), 0)]:
        wave = srd.telemetry(rng, sequence=sequence)
        iq[start : start + len(wave)] = wave
    rows = list(listen_sensors.read(iq, rate, "telemetry-crc8"))
    assert [(check, row["sequence"]) for _, check, row in rows] == [
        ("CRC-8/MAXIM-DOW", 7),
        ("CRC-8/MAXIM-DOW", 0),
    ]
    hits = sweep(ShortRange(), iq, rate, 75000)
    [hit] = [h for h in hits if h.type == "telemetry-crc8"]
    assert hit.facts["sequence_continues"] is True
    assert "sequence" not in hit.facts and not hit.content


def fsk_clip(frames):
    iq = mix([], 440000000, 240000, 0.5, np.random.default_rng(47))
    prefix = np.unpackbits(np.array([85] * 8 + [10, 188], np.uint8))
    for i, frame in enumerate(frames):
        wave = gfsk(np.r_[prefix, frame, np.uint8(1)], 8, 240000, 18000, 0)
        start = 10000 + i * 25000
        iq[start : start + len(wave)] += 0.15 * wave
    return iq


@pytest.mark.parametrize("bad", [False, True])
def test_pn9_length_and_check(run, bad):
    rule = (
        FSK
        + """
lengths = [15, 16]
[body]
length_octet = 0
extra_octets = 3
whitening = "pn9"
check = "CMS"
"""
    )
    frames = []
    for size in (12, 13, 12):
        payload = np.random.default_rng(len(frames)).bytes(size)
        coded = srd._cc_encode(payload, bad)
        frames.append(np.unpackbits(np.array(coded, np.uint8)))
    iq = fsk_clip(frames)
    assert run(rule, iq, 240000) == {
        "certainty": "MEASURED" if bad else "DECODED",
        "bursts": 3,
        "trials": 3,
        "matches": 0 if bad else 3,
        "facts": {"symbol_rate": 30000, "octets": [15, 16]},
    }
    assert run(rule.replace('"pn9"', '"none"'), iq, 240000)["certainty"] == "UNKNOWN"


def test_additive_sum_never_grants_a_decode(run):
    frames = [np.unpackbits(np.array([5, 3, 7, 1, i, i + 16], np.uint8)) for i in range(3)]
    report = run(FSK + '[body]\noctets = 6\ncheck = "sum8"', fsk_clip(frames), 240000)
    assert report["trials"] == report["matches"] == 3
    assert report["certainty"] == "MEASURED"


def test_manchester_and_private_repeat_key(run):
    frames = []
    for i in range(3):
        body = np.array([0x30, i, 85, 33, 45, 185, 247], np.uint8)
        check = bits_of(crc(np.unpackbits(body[1:], bitorder="little"), 0x31, 8), 8)[::-1]
        bits = np.r_[np.unpackbits(body), check]
        frames.append(np.column_stack((bits, 1 - bits)).ravel())
    iq = fsk_clip(frames)
    layout = """
[body]
octets = 8
coding = "manchester"
check = "MAXIM-DOW"
check_start = 1
"""
    assert run(FSK + layout, iq, 240000)["certainty"] == "DECODED"
    assert run(FSK + "repeats = 2\n" + layout, iq, 240000)["certainty"] == "UNKNOWN"
    assert run(FSK + "repeats = 2\nprivate_bits = [0, 8]\n" + layout, iq, 240000) == {
        "certainty": "MEASURED",
        "bursts": 3,
        "trials": 3,
        "matches": 3,
        "facts": {"symbol_rate": 30000, "octets": [8]},
    }
    frames[0][0] = frames[0][1]
    assert run(FSK + layout, fsk_clip(frames), 240000)["bursts"] == 2


@pytest.mark.parametrize(
    "rule",
    [
        FSK + "[body]\noctets = true",
        FSK + "[body]\noctets = 99999999",
        FSK + "[body]\noctets = 12\ncheck = 'arbitrary'",
        FSK + "[body]\noctets = 12\ncheck = 'CMS'\ncheck_start = 10",
        FSK + "repeats = 2\nprivate_bits = [2, 97]\n[body]\noctets = 12",
        FSK.replace("octets", "address") + "[body]\noctets = 12",
        FSK + "[body]\nlength_octet = 2\nextra_octets = 1",
        PULSE.replace("280", "620"),
        PULSE.replace("repeats = 3", "repeats = 1"),
        HEADER.replace("76800", "nan"),
        HEADER.replace("24", "25"),
        HEADER + "certainty = 'decoded'",
        "#" * 16385,
    ],
)
def test_reject_before_opening_clip(tmp_path, capsys, rule):
    path = tmp_path / "invalid.toml"
    path.write_text(rule)
    for command in ("analyse", "listen"):
        assert cli.main([command, "packet", str(path), "absent.sigmf-meta"]) == 2
        output = capsys.readouterr()
        assert not output.out and output.err

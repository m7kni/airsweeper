"""Invented M.1371-6 payloads sent through a single GMSK channel."""

import numpy as np
import pytest

from airsweeper.synth import hdlc as tx
from airsweeper.synth.base import bits_of, gfsk

RATE = 48_000
SENDER = "999000001"
RECEIVER = "999000002"


@pytest.fixture
def ais_reader():
    from airsweeper import listen_ais

    return listen_ais.read


def _payload(kind, *fields):
    bits = [bits_of(kind, 6), bits_of(1, 2), bits_of(int(SENDER), 30)]
    for value, width in fields:
        bits.append(tx.six_bit(value, width) if isinstance(value, str) else bits_of(value, width))
    return np.packbits(np.concatenate(bits)).tobytes()


def _burst(raw, *, offset=0, damaged=False, close=True, trained=True):
    body = tx.frame(raw)
    if damaged:
        body[0] ^= 1  # Change a repeat bit, without changing the FCS or the stuffing.
    preamble = [0, 1] * 12 if trained else [0, 0] * 12
    bits = np.concatenate([[0, 0] * 4, preamble, tx.FLAG, body, tx.FLAG if close else [], [0] * 8])
    wave = gfsk(tx.nrzi(bits.astype(np.uint8)), 5, RATE, 2400.0, 0.4)
    turn = np.exp(2j * np.pi * offset / RATE * np.arange(len(wave)))
    return (wave * turn).astype(np.complex64)


def _read_one(read, payload, **options):
    samples = np.pad(_burst(payload, offset=625, **options), (128, 256))
    [(delay, check, fields)] = read(samples, RATE, "ais")
    assert delay == pytest.approx((128 + 32 * 5) / RATE, abs=1 / 9600)
    assert check == "HDLC CRC-16 FCS"
    assert fields["mmsi"] == SENDER
    assert fields["parties"][0] == {"scheme": "mmsi", "role": "sender", "value": SENDER}
    assert fields["repeat_indicator"] == 1
    assert fields["frame_hex"] == payload.hex()
    return fields


def _assert_fields(fields, **expected):
    assert {key: fields[key] for key in expected} == expected


def _motion(*, unavailable=False):
    if unavailable:
        return ((1023, 10), (0, 1), (181 * 600_000, 28), (91 * 600_000, 27), (3600, 12))
    return ((126, 10), (1, 1), (-1500, 28), (750, 27), (1234, 12))


def _assert_fix(fields):
    _assert_fields(fields, position_format="ais", latitude=0.00125, longitude=-0.0025)


@pytest.mark.parametrize("kind", [1, 2, 3, 18, 19])
def test_class_a_and_b_positions(ais_reader, kind):
    first = ((7, 4), (-10, 8)) if kind in (1, 2, 3) else ((0, 8),)
    if kind == 19:
        rest = (
            (0, 4),
            ("TRIAL VESSEL", 20),
            (36, 8),
            (7, 9),
            (3, 9),
            (2, 6),
            (1, 6),
            (8, 4),
            (0, 7),
        )
    else:
        rest = ((0, 25),)
    fields = _read_one(ais_reader, _payload(kind, *first, *_motion(), (276, 9), (42, 6), *rest))
    _assert_fields(fields, message_type=kind, course_deg=123.4, heading=276, timestamp_second=42)
    assert fields["speed_kmh"] == pytest.approx(23.3352)
    assert fields["measurements"] == [
        {
            "name": "heading",
            "unit": "deg",
            "value": 276,
            "party": {"scheme": "mmsi", "value": SENDER},
        }
    ]
    _assert_fix(fields)
    if kind in (1, 2, 3):
        assert fields["nav_status"] == 7
        assert fields["rate_of_turn_deg_min"] == pytest.approx(-4.464, abs=0.001)
    else:
        assert "nav_status" not in fields and "rate_of_turn_deg_min" not in fields
    if kind == 19:
        _assert_fields(fields, vessel_name="TRIAL VESSEL", ship_type=36, epfd_type=8)


def test_base_station_time_and_fix(ais_reader):
    payload = _payload(
        4,
        (2040, 14),
        (2, 4),
        (29, 5),
        (8, 5),
        (23, 6),
        (59, 6),
        (1, 1),
        (-1500, 28),
        (750, 27),
        (7, 4),
        (0, 30),
    )
    fields = _read_one(ais_reader, payload)
    _assert_fix(fields)
    _assert_fields(fields, message_type=4, position_utc="2040-02-29T08:23:59+00:00", epfd_type=7)


def test_static_voyage_and_class_b_parts(ais_reader):
    dimensions = ((12, 9), (5, 9), (3, 6), (2, 6))
    voyage = _payload(
        # The invented IMO has a deliberately invalid check digit.
        5,
        (1, 2),
        (1_000_000, 30),
        ("TEST2", 7),
        ("TRIAL VESSEL", 20),
        (37, 8),
        *dimensions,
        (3, 4),
        (10, 4),
        (24, 5),
        (13, 5),
        (38, 6),
        (27, 8),
        ("NO SUCH PORT", 20),
        (0, 2),
    )
    fields = _read_one(ais_reader, voyage)
    _assert_fields(
        fields,
        message_type=5,
        vessel_name="TRIAL VESSEL",
        callsign="TEST2",
        ship_type=37,
        draught=2.7,
        destination="NO SUCH PORT",
        eta={"month": 10, "day": 24, "hour": 13, "minute": 38},
    )
    assert fields["imo"] == 1_000_000
    assert fields["measurements"] == [
        {"name": "draught", "unit": "m", "value": 2.7, "party": {"scheme": "mmsi", "value": SENDER}}
    ]
    assert fields["parties"][1:] == [{"scheme": "callsign", "role": "sender", "value": "TEST2"}]
    dims = {"to_bow_m": 12, "to_stern_m": 5, "to_port_m": 3, "to_starboard_m": 2}
    assert fields["dimensions"] == dims
    assert "position_format" not in fields

    part_a = _read_one(ais_reader, _payload(24, (0, 2), ("TRIAL VESSEL B", 20)))
    _assert_fields(part_a, message_type=24, part_number=0, vessel_name="TRIAL VESSEL B")
    assert "callsign" not in part_a

    part_b = _read_one(
        ais_reader, _payload(24, (1, 2), (38, 8), (0, 42), ("TEST3", 7), *dimensions, (0, 6))
    )
    _assert_fields(
        part_b, message_type=24, part_number=1, callsign="TEST3", ship_type=38, dimensions=dims
    )
    assert part_b["parties"][1:] == [{"scheme": "callsign", "role": "sender", "value": "TEST3"}]
    assert "vessel_name" not in part_b


def test_sar_aircraft_speed_and_altitude(ais_reader):
    raw = _payload(
        9, (681, 12), (125, 10), (1, 1), (-1500, 28), (750, 27), (2535, 12), (12, 6), (0, 34)
    )
    fields = _read_one(ais_reader, raw)
    _assert_fix(fields)
    _assert_fields(
        fields,
        message_type=9,
        altitude_m=681,
        speed_kmh=231.5,
        course_deg=253.5,
        timestamp_second=12,
    )


@pytest.mark.parametrize("kind", [12, 14])
def test_safety_text_and_receiver(ais_reader, kind):
    address = ((2, 2), (int(RECEIVER), 30), (1, 1), (0, 1)) if kind == 12 else ((0, 2),)
    fields = _read_one(ais_reader, _payload(kind, *address, ("INVENTED SAFETY NOTE", 20)))
    _assert_fields(fields, message_type=kind, text="INVENTED SAFETY NOTE")
    assert fields["parties"][1:] == (
        [{"scheme": "mmsi", "role": "receiver", "value": RECEIVER}] if kind == 12 else []
    )


def test_aid_to_navigation_name_extension(ais_reader):
    raw = _payload(
        21,
        (9, 5),
        ("INVENTED MARKER ABC ", 20),
        (1, 1),
        (-1500, 28),
        (750, 27),
        (1, 9),
        (2, 9),
        (3, 6),
        (4, 6),
        (2, 4),
        (11, 6),
        (0, 1),
        (0, 8),
        (0, 1),
        (1, 1),
        (0, 2),
        ("EFG", 3),
    )
    fields = _read_one(ais_reader, raw)
    _assert_fix(fields)
    _assert_fields(
        fields, message_type=21, aton_name="INVENTED MARKER ABC EFG", aton_type=9, virtual_aid=True
    )


def _long_range():
    return _payload(27, (1, 1), (0, 1), (8, 4), (-3, 18), (12, 17), (12, 6), (227, 9), (0, 2))


def test_long_range_and_unavailable_values(ais_reader):
    fields = _read_one(ais_reader, _long_range())
    _assert_fields(
        fields,
        message_type=27,
        position_format="ais",
        latitude=0.02,
        longitude=-0.005,
        course_deg=227,
        speed_kmh=22.224,
        nav_status=8,
    )
    missing = _read_one(
        ais_reader,
        _payload(1, (15, 4), (-128, 8), *_motion(unavailable=True), (511, 9), (60, 6), (0, 25)),
    )
    assert not missing.keys() & {
        "latitude",
        "longitude",
        "position_format",
        "course_deg",
        "speed_kmh",
        "heading",
        "timestamp_second",
        "rate_of_turn_deg_min",
        "measurements",
    }


def test_ais_reader_rejects_bad_checks_and_layouts(ais_reader):
    good = _long_range()
    bursts = [
        _burst(good, damaged=True),
        _burst(good[:-1]),  # A fresh, correct FCS over a length not allowed for type 27.
        _burst(good, close=False),
        _burst(good, trained=False),
        _burst(_payload(24, (1, 2), (0, 120))),  # Part B has a different length from part A.
        _burst(_payload(8, (0, 2), (0, 16))),  # A checked but unsupported binary message.
    ]
    for wave in bursts:
        assert list(ais_reader(np.pad(wave, (128, 256)), RATE, "ais")) == []
    for seed in range(4):
        rng = np.random.default_rng(seed)
        noise = rng.normal(size=(RATE * 2, 2)).astype(np.float32).view(np.complex64).ravel()
        assert list(ais_reader(noise, RATE, "ais")) == []


def test_ais_reader_keeps_repeats_across_block_edges(ais_reader):
    from scipy.signal import resample_poly

    payload = _long_range()
    wave = _burst(payload, offset=-1020)
    # The opening flag is right at the block edge, with training before it.
    starts = (RATE - 32 * 5, RATE + 4 * len(wave))
    samples = np.zeros(RATE * 2, np.complex64)
    for first in starts:
        samples[first : first + len(wave)] = wave
    rows = list(ais_reader(resample_poly(samples, 25, 48), 25_000, "ais"))
    assert [item[2]["frame_hex"] for item in rows] == [payload.hex(), payload.hex()]
    assert [item[0] for item in rows] == pytest.approx(
        [(at + 32 * 5) / RATE for at in starts], abs=1 / 9600
    )

"""Public LF/MF frames from invented IQ only, at the future listen/harvest reader boundary."""

from datetime import datetime
from importlib import import_module
from importlib.util import find_spec

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper.listen.bank import channels
from airsweeper.listen.recordings import Cut
from airsweeper.synth.scene import write_scene
from airsweeper.synth.timebeacons import clock_iq, dgps_bits, msk_iq

_MINUTES = (73, 11, 30, 4, 23, 59), (73, 12, 1, 5, 0, 0)
_CLOCK_RATE = 4000
_BEACON_RATE = 6400


def _reader(mode):
    path = f"airsweeper.listen_{'dgps' if mode == 'dgps' else 'timebeacons'}"
    assert find_spec(path) is not None, "public time/navigation beacon reader is missing"
    return import_module(path).read


def _noise(size, seed):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(size) + 1j * rng.standard_normal(size)).astype(np.complex64)


@pytest.mark.parametrize("mode", ["msf60", "dcf77"])
def test_timebeacon_clock_frames(mode):
    rate = _CLOCK_RATE
    iq = clock_iq(mode, rate, _MINUTES)
    iq += 0.13 * _noise(len(iq), 28)
    rows = list(_reader(mode)(iq, rate, mode))
    assert [row[0] for row in rows] == pytest.approx([0.437, 60.437], abs=0.02)
    assert [row[1] for row in rows] == ["odd parity" if mode == "msf60" else "even parity"] * 2
    assert [
        tuple(data[key] for key in ("year_of_century", "month", "day", "weekday", "hour", "minute"))
        for _, _, data in rows
    ] == list(_MINUTES)
    assert all(data["utc_offset_minutes"] == (0 if mode == "msf60" else 60) for _, _, data in rows)


@pytest.mark.parametrize("mode,data_bit,check_bit", [("msf60", 50, 57), ("dcf77", 22, 28)])
def test_timebeacon_clock_rejects_single_bit_damage(mode, data_bit, check_bit):
    read = _reader(mode)
    iq = clock_iq(mode, _CLOCK_RATE, _MINUTES, flips=[(0, check_bit, int(mode == "msf60"))])
    assert not list(read(iq, _CLOCK_RATE, mode))
    # 04/05 become the plausible and still consecutive 06/07, but both checks now fail.
    minutes = ((73, 12, 1, 5, 13, 4), (73, 12, 1, 5, 13, 5))
    iq = clock_iq(mode, _CLOCK_RATE, minutes, flips=[(0, data_bit, 0), (1, data_bit, 0)])
    assert not list(read(iq, _CLOCK_RATE, mode))


@pytest.mark.parametrize("mode", ["msf60", "dcf77"])
def test_timebeacon_clock_needs_consecutive_complete_minutes(mode):
    read = _reader(mode)
    rate = _CLOCK_RATE
    two = clock_iq(mode, rate, _MINUTES)
    assert not list(read(two[: -2 * rate], rate, mode))
    repeated = clock_iq(mode, rate, (_MINUTES[0], _MINUTES[0]))
    assert not list(read(repeated, rate, mode))
    # Plausible parity-checked minutes (even consecutive if misread as binary), but invalid BCD.
    invalid = clock_iq(
        mode,
        rate,
        ((73, 12, 1, 5, 0, 8), (73, 12, 1, 5, 0, 9)),
        flips=[
            (0, 49 if mode == "msf60" else 22, 0),
            (1, 49 if mode == "msf60" else 22, 0),
            (0, 57 if mode == "msf60" else 28, int(mode == "msf60")),
            (1, 57 if mode == "msf60" else 28, int(mode == "msf60")),
        ],
    )
    assert not list(read(invalid, rate, mode))


@pytest.mark.parametrize("baud", [50, 100, 200])
def test_timebeacon_dgps_frames(baud):
    bits = dgps_bits()
    rate = _BEACON_RATE
    iq = msk_iq(bits, rate, baud, offset_hz=1.7)
    iq += 0.09 * _noise(len(iq), 29 + baud)
    rows = list(_reader("dgps")(iq, rate, "dgps"))
    assert [t for t, _, _ in rows] == pytest.approx(
        [17 / rate + s / baud for s in (2, 92, 182)], abs=0.25 / baud
    )
    assert [check for _, check, _ in rows] == ["RTCM word parity"] * 3
    assert [fields for _, _, fields in rows] == [
        {
            "type": "dgps",
            "message_type": 6,
            "data_words": 1,
            "z_count": 1234,
            "sequence": seq,
            "station_health": 6,
            "symbol_rate": baud,
        }
        for seq in (7, 0, 1)
    ]


@pytest.mark.parametrize("at", [2 + 90 + 13, 2 + 90 + 56, 2 + 90 + 60, 2 + 90 + 89])
def test_timebeacon_dgps_rejects_header_payload_and_link_damage(at):
    bits = dgps_bits()
    bits[at] ^= 1
    iq = msk_iq(bits, _BEACON_RATE, 100)
    assert not list(_reader("dgps")(iq, _BEACON_RATE, "dgps"))


def test_timebeacon_dgps_requires_complete_sequence():
    read = _reader("dgps")
    rate = _BEACON_RATE
    for bits in (dgps_bits()[:-1], dgps_bits(sequences=(7, 1, 2))):
        assert not list(read(msk_iq(bits, rate, 100), rate, "dgps"))


@pytest.mark.parametrize("mode", ["msf60", "dcf77", "dgps"])
def test_timebeacon_rejects_noise_and_unchecked_modulation(mode):
    read = _reader(mode)
    for seed in (1, 9, 26, 42):
        if mode == "dgps":
            rate = _BEACON_RATE
            bits = np.random.default_rng(seed).integers(0, 2, 2200, dtype=np.uint8)
            # Plant the real preamble both ways in continuous, otherwise arbitrary MSK.
            bits[12:20], bits[77:85] = [0, 1, 1, 0, 0, 1, 1, 0], [1, 0, 0, 1, 1, 0, 0, 1]
            iq = msk_iq(bits, rate, 100)
        else:
            rate = _CLOCK_RATE
            rng = np.random.default_rng(seed)
            fields = clock_iq(mode, rate, _MINUTES)
            # Keep the second cadence and framing but destroy the check bits.
            flips = [
                (0, second, int(mode == "msf60"))
                for second in ((54, 56) if mode == "msf60" else (28, 35))
            ]
            iq = clock_iq(mode, rate, _MINUTES, flips=flips) * rng.uniform(0.8, 1.2, len(fields))
        assert not list(read(iq, rate, mode))
        assert not list(read(_noise(len(iq), seed), rate, mode))


@pytest.mark.parametrize("mode", ["msf60", "dcf77", "dgps"])
def test_invented_beacon_cut(tmp_path, mode):
    # Exercise the existing file bank without registering the modes or opening a database.
    if mode == "dgps":
        rate, count = _BEACON_RATE, 3
        base = msk_iq(dgps_bits(), rate, 100, offset_hz=1.7)
    else:
        rate, count = _CLOCK_RATE, 2
        base = clock_iq(mode, rate, _MINUTES)
    input_rate = 32000
    centre, tune = 1_000_000, 1_001_000  # Invented RF; intentionally off a channel-bank bin.
    wide = resample_poly(base, input_rate // rate, 1)
    shift = 2j * np.pi * (tune - centre) * np.arange(len(wide)) / input_rate
    wide *= (0.6 * np.exp(shift)).astype(np.complex64)
    meta = write_scene(tmp_path, "invented", wide, centre, input_rate)
    cut = Cut(
        data=tmp_path / meta.file,
        start=datetime.fromisoformat(meta.start),
        rate=meta.rate_hz,
        centre=centre,
        width=meta.usable_hz,
        datatype=meta.format,
        scale=meta.full_scale,
        first=0,
        stop=meta.samples,
        frames=(),
        known_end=True,
    )
    iq = np.concatenate([chunk[0] for chunk in channels(cut, [tune], 1, rate)])
    rows = list(_reader(mode)(iq, rate, mode))
    assert [fields["type"] for _, _, fields in rows] == [mode] * count
    if mode == "dgps":
        assert [fields["sequence"] for _, _, fields in rows] == [7, 0, 1]
    else:
        assert [fields["minute"] for _, _, fields in rows] == [59, 0]

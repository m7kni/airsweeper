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
def test_timebeacon_clock_single_minute_parity(mode, data_bit, check_bit):
    read = _reader(mode)
    iq = clock_iq(mode, _CLOCK_RATE, _MINUTES, flips=[(0, check_bit, int(mode == "msf60"))])
    rows = list(read(iq, _CLOCK_RATE, mode))
    assert [row[2]["minute"] for row in rows] == [0]
    # 04/05 become the plausible and still consecutive 06/07, but both checks now fail.
    minutes = ((73, 12, 1, 5, 13, 4), (73, 12, 1, 5, 13, 5))
    iq = clock_iq(mode, _CLOCK_RATE, minutes, flips=[(0, data_bit, 0), (1, data_bit, 0)])
    assert not list(read(iq, _CLOCK_RATE, mode))


@pytest.mark.parametrize("mode", ["msf60", "dcf77"])
def test_timebeacon_clock_decodes_complete_minutes_independently(mode):
    read = _reader(mode)
    rate = _CLOCK_RATE
    two = clock_iq(mode, rate, _MINUTES)
    assert [row[2]["minute"] for row in read(two[: -2 * rate], rate, mode)] == [59]
    repeated = clock_iq(mode, rate, (_MINUTES[0], _MINUTES[0]))
    assert [row[2]["minute"] for row in read(repeated, rate, mode)] == [59, 59]
    one = clock_iq(mode, rate, _MINUTES[:1])
    assert [row[2]["minute"] for row in read(one, rate, mode)] == [59]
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


def test_expanded_decoder_checkpoint_revisions():
    from airsweeper import listen, listen_dgps, listen_space, listen_timebeacons

    assert listen._reader_revision("iridium") == listen_space.BAND_VERSION == 6
    assert listen._reader_revision("dgps") == listen_dgps.VERSION == 3
    for mode in ("msf60", "dcf77", "tdf162"):
        assert listen._reader_revision(mode) == listen_timebeacons.VERSION == 3
    for mode in (
        "orbcomm",
        "inmarsat-c",
        "inmarsat-aero-600",
        "inmarsat-aero-1200",
        "inmarsat-aero-10500",
        "inmarsat-aero-8400",
        "lrpt",
        "hrpt",
    ):
        assert listen._reader_revision(mode) == listen_space.VERSION == 7
    assert listen._reader_revision("sat-telemetry") == (
        f"{listen.reader('ax25').VERSION}+{listen_space.VERSION}"
    )


def test_timebeacon_dcf77_weather_dst_and_leap_bits():
    read = _reader("dcf77")
    iq = clock_iq(
        "dcf77",
        _CLOCK_RATE,
        _MINUTES[:1],
        flips=[(0, 1, 0), (0, 15, 0), (0, 16, 0), (0, 17, 0), (0, 18, 0), (0, 19, 0)],
    )
    [(_, check, data)] = read(iq, _CLOCK_RATE, "dcf77")
    assert check == "even parity"
    assert data["weather_bits"] == [0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert (data["r"], data["a1"], data["a2"]) == (True, True, True)
    assert (data["z1"], data["z2"], data["utc_offset_minutes"]) == (True, False, 120)


def test_timebeacon_msf_dut1_and_summer_time_bits():
    read = _reader("msf60")
    iq = clock_iq(
        "msf60",
        _CLOCK_RATE,
        _MINUTES[:1],
        flips=[
            (0, 1, 1),
            (0, 2, 1),
            (0, 9, 1),
            (0, 10, 1),
            (0, 11, 1),
            (0, 53, 1),
            (0, 58, 1),
        ],
    )
    [(_, check, data)] = read(iq, _CLOCK_RATE, "msf60")
    assert check == "odd parity"
    assert data["dut1"] == -0.3
    assert data["dut1_bits"] == [0] * 8 + [1, 1, 1, 0, 0, 0, 0, 0]
    assert data["summer_time_warning"] is True
    assert data["summer_time"] is True and data["utc_offset_minutes"] == 60


def test_timebeacon_tdf162_minutes_and_bits():
    read = _reader("tdf162")
    iq = clock_iq("tdf162", _CLOCK_RATE, _MINUTES)
    rows = list(read(iq, _CLOCK_RATE, "tdf162"))
    assert [row[0] for row in rows] == pytest.approx([0.437, 60.437], abs=0.01)
    assert [row[1] for row in rows] == ["even parity and Hamming weight"] * 2
    assert [
        tuple(data[key] for key in ("year_of_century", "month", "day", "weekday", "hour", "minute"))
        for _, _, data in rows
    ] == list(_MINUTES)
    assert all(data["utc_offset_minutes"] == 60 for _, _, data in rows)
    one = clock_iq("tdf162", _CLOCK_RATE, _MINUTES[:1], flips=[(0, 17, 0), (0, 18, 0)])
    [(_, _, data)] = read(one, _CLOCK_RATE, "tdf162")
    assert (data["z1"], data["z2"], data["utc_offset_minutes"]) == (True, False, 120)
    damaged = clock_iq("tdf162", _CLOCK_RATE, _MINUTES[:1], flips=[(0, 28, 0)])
    assert not list(read(damaged, _CLOCK_RATE, "tdf162"))
    assert not list(read(_noise(len(iq), 44), _CLOCK_RATE, "tdf162"))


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
            "station_id": 0,
            "parties": [{"scheme": "dgps", "role": "sender", "value": "0"}],
            "frame_hex": f"661800{((1234 << 11) | (seq << 8) | (1 << 3) | 6):06x}aaaaaa",
            "symbol_rate": baud,
            "certainty": "decoded",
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
                (minute, second, int(mode == "msf60"))
                for minute in (0, 1)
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


def _dgps_bits_value(value, bits):
    if value < 0:
        value += 1 << bits
    return [(value >> (bits - 1 - index)) & 1 for index in range(bits)]


def _dgps_words(bits):
    bits = list(bits)
    while len(bits) % 24:
        bits.append(0)
    return [
        int("".join(map(str, bits[index : index + 24])), 2) for index in range(0, len(bits), 24)
    ]


def test_timebeacon_dgps_type3_almanac_and_text(tmp_path):
    import math
    from datetime import UTC, datetime

    from airsweeper import listen_store
    from airsweeper.listen import decode_channel
    from airsweeper.listen.recordings import Cut

    lat, lon, height = -33.86, 151.2, 40.0
    a = 6378137.0
    f = 1 / 298.257223563
    e2 = f * (2 - f)
    phi, lam = math.radians(lat), math.radians(lon)
    radius = a / math.sqrt(1 - e2 * math.sin(phi) ** 2)
    x = (radius + height) * math.cos(phi) * math.cos(lam)
    y = (radius + height) * math.cos(phi) * math.sin(lam)
    z = (radius * (1 - e2) + height) * math.sin(phi)
    type3 = _dgps_words(
        _dgps_bits_value(round(x / 0.01), 32)
        + _dgps_bits_value(round(y / 0.01), 32)
        + _dgps_bits_value(round(z / 0.01), 32)
    )
    almanac_bits = (
        _dgps_bits_value(round(-33.8 / 0.002747), 16)
        + _dgps_bits_value(round(151.2 / 0.005493), 16)
        + _dgps_bits_value(300, 10)
        + _dgps_bits_value(round((304.5 - 190.0) / 0.1), 12)
        + _dgps_bits_value(0, 2)
        + _dgps_bits_value(321, 10)
        + _dgps_bits_value(5, 3)
        + _dgps_bits_value(0, 1)
        + _dgps_bits_value(0, 2)
    )
    type7 = _dgps_words(almanac_bits)
    text = b"TEST BEACON"
    type16 = [
        int.from_bytes(text[index : index + 3].ljust(3, b"\0"), "big")
        for index in range(0, len(text), 3)
    ]
    bits = dgps_bits(
        messages=[
            {"kind": 3, "station": 655, "sequence": 7, "data": type3},
            {"kind": 7, "station": 655, "sequence": 0, "data": type7},
            {"kind": 16, "station": 655, "sequence": 1, "data": type16},
        ]
    )
    iq = msk_iq(bits, _BEACON_RATE, 100)
    rows = list(_reader("dgps")(iq, _BEACON_RATE, "dgps"))
    assert [check for _, check, _ in rows] == ["RTCM word parity"] * 3
    base, almanac, safety = [fields for _, _, fields in rows]
    assert base["station_id"] == 655 and base["parties"][0]["scheme"] == "dgps"
    assert base["message_type"] == 3
    assert base["latitude"] == pytest.approx(lat, abs=1e-5)
    assert base["longitude"] == pytest.approx(lon, abs=1e-5)
    assert base["altitude_m"] == pytest.approx(height, abs=0.05)
    assert bytes.fromhex(base["frame_hex"]).startswith(bytes.fromhex("660e8f"))
    assert almanac["message_type"] == 7
    assert almanac["almanac"] == [
        {
            "latitude": pytest.approx(-33.8, abs=0.004),
            "longitude": pytest.approx(151.2, abs=0.006),
            "range_km": 300,
            "frequency_khz": 304.5,
            "health": 0,
            "station_id": 321,
            "bitrate": 200,
            "fsk": False,
        }
    ]
    assert safety["message_type"] == 16 and safety["text"] == "TEST BEACON"
    assert bytes.fromhex(safety["frame_hex"]).endswith(b"TEST BEACON\x00")

    cut = Cut(
        tmp_path / "absent.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        _BEACON_RATE,
        304000,
        0,
        "ci8",
        128,
        len(iq),
        None,
        (),
    )
    batch = decode_channel(
        cut, 304000, iq.astype("c8"), "dgps", work=tmp_path, channel_rate=_BEACON_RATE
    )
    assert len(batch.positions) == 1 and batch.positions[0]["format"] == "dgps"
    assert batch.positions[0]["check"] == "RTCM word parity"
    assert [row["decoded"]["message_type"] for row in batch.messages] == [7, 16]
    with listen_store.run(tmp_path / "listen.db", {}) as store:
        listen_store.save_batch(store, tmp_path, {"path": str(cut.data)}, "key", vars(batch))
        db, _ = store
        assert db.execute("select count(*) from positions").fetchone()[0] == 1
        assert db.execute("select raw from messages where fields like '%TEST BEACON%'").fetchone()[
            0
        ] == bytes.fromhex(safety["frame_hex"])

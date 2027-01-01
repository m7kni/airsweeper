"""Invented checked aviation frames, from RF through the packet reader and event projection."""

from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_devices, listen_metadata, listen_modes
from airsweeper.harvest.events import packet_events
from airsweeper.synth import listen_modes as tx
from airsweeper.synth import modes, uat
from airsweeper.synth.base import bits_of

MODE_S_RATE = 4_000_000


def _word(width, *fields):
    """Pack (first bit, last bit, value) tuples numbered from one, MSB first."""
    return sum(
        (value % (1 << (last - first + 1))) << (width - last) for first, last, value in fields
    )


def _reply(df, mb=0, *, address=modes.AIRCRAFT[0], header=0):
    fields = (df << 27) | header
    width = 88 if df >= 16 else 32
    return modes._frame(bits_of((fields << 56) | mb if df >= 16 else fields, width), address)


def test_clear_aviation_ap_identity():
    dfs = (0, 4, 5, 16, 20, 21)
    header = _word(32, (6, 8, 3), (9, 13, 4), (14, 19, 17))
    frames = [_reply(df, header=header if df in (4, 5, 20, 21) else 0) for df in dfs]
    iq = tx.traffic(frames[1], tx.squitter(0), *frames)
    rows, checks = listen_modes.read_counted(iq, MODE_S_RATE, "mode-s")
    assert checks == (1, 0)
    _, _, direct = rows[0]
    replies = rows[1:]
    assert [(check, fields["df"]) for _, check, fields in replies] == [
        ("CRC-24/AP", df) for df in dfs
    ]
    for frame, (_, _, fields) in zip(frames, replies, strict=True):
        assert fields.get("icao") == direct["icao"], "AP reply lost its confirmed ICAO24"
        assert fields["parties"] == direct["parties"]
        assert fields["frame_hex"] == np.packbits(frame).tobytes().hex()
        assert {k: fields[k] for k in ("fs", "dr", "um") if k in fields} == (
            {"fs": 3, "dr": 4, "um": 17} if fields["df"] in (4, 5, 20, 21) else {}
        )


def _flight_id(text):
    alphabet = " ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return _word(
        48,
        *(
            (
                i * 6 + 1,
                i * 6 + 6,
                32 if char == " " else ord(char) if char.isdigit() else alphabet.index(char),
            )
            for i, char in enumerate(text.ljust(8))
        ),
    )


_VERTICAL_INTENT = _word(56, (1, 1, 1), (2, 13, 625), (27, 27, 1), (28, 39, 2132))
_WEATHER = _word(
    56,
    (1, 4, 2),
    (5, 5, 1),
    (6, 14, 28),
    (15, 23, 256),
    (24, 34, -138),
    (35, 35, 1),
    (36, 46, 300),
)
_TRACK_TURN = _word(
    56,
    (1, 1, 1),
    (2, 11, -64),
    (12, 12, 1),
    (13, 23, 512),
    (24, 24, 1),
    (25, 34, 150),
    (35, 35, 1),
    (36, 45, -48),
    (46, 46, 1),
    (47, 56, 160),
)
_HEADING_SPEED = _word(
    56,
    (1, 1, 1),
    (2, 12, 1536),
    (13, 13, 1),
    (14, 23, 280),
    (24, 24, 1),
    (25, 34, 180),
    (35, 35, 1),
    (36, 45, -20),
    (46, 46, 1),
    (47, 56, -19),
)


@pytest.mark.parametrize(
    ("df", "payload", "register", "expected", "measurements"),
    [
        (20, (0x20 << 48) | _flight_id("TEST42"), "2,0", {"callsign": "TEST42"}, {}),
        (
            21,
            _VERTICAL_INTENT,
            "4,0",
            {"mcp_altitude_ft": 10000, "qnh_hpa": 1013.2},
            {"mcp_altitude": (10000, "ft"), "qnh": (1013.2, "hPa")},
        ),
        (
            20,
            _WEATHER,
            "4,4",
            {"wind_speed_kt": 28, "wind_direction_deg": 180, "temperature_c": -34.5},
            {
                "wind_speed": (28, "kn"),
                "wind_direction": (180, "deg"),
                "temperature": (-34.5, "Cel"),
            },
        ),
        (
            20,
            _TRACK_TURN,
            "5,0",
            {
                "roll_deg": -11.25,
                "course_deg": 90,
                "ground_speed_kt": 300,
                "track_rate_deg_s": -1.5,
                "tas_kt": 320,
            },
            {"tas": (320, "kn")},
        ),
        (
            21,
            _HEADING_SPEED,
            "6,0",
            {
                "heading_deg": 270,
                "ias_kt": 280,
                "mach": 0.72,
                "baro_vertical_rate_fpm": -640,
                "inertial_vertical_rate_fpm": -608,
            },
            {"ias": (280, "kn"), "mach": (0.72, "1")},
        ),
    ],
)
def test_clear_aviation_comm_b_fields(df, payload, register, expected, measurements):
    b = modes.AIRCRAFT[1]
    iq = tx.traffic(
        tx.squitter(0),
        tx.squitter(0, address=b),
        _reply(df, payload),
        _reply(df, payload, address=b),
        _reply(df, payload),
    )
    _, _, first, other, last = [
        fields for _, _, fields in listen_modes.read(iq, MODE_S_RATE, "mode-s")
    ]
    if register != "2,0":
        assert "bds" not in first and "bds" not in other
    assert last.get("bds") == register, "validated Comm-B register missing"
    for key, value in expected.items():
        assert last[key] == (pytest.approx(value) if isinstance(value, float) else value)
    normal = listen_metadata.normalise({"decoded": last}, "mode-s", "messages")
    actual = {m["name"]: (m["value"], m["unit"]) for m in normal.get("measurements", ())}
    assert actual == measurements


def test_clear_aviation_comm_b_rejects_ambiguity_and_noise():
    # This can be a 300-knot track and turn report or a Mach .6 heading and speed report.
    overlap = _word(
        56,
        (1, 1, 1),
        (12, 12, 1),
        (13, 13, 1),
        (14, 23, 200),
        (24, 24, 1),
        (25, 34, 150),
        (46, 46, 1),
        (47, 56, 150),
    )
    malformed = [
        0,
        overlap,
        _VERTICAL_INTENT | (1 << 16),  # reserved bit 40 set
        _WEATHER | (1 << 50),  # 284-knot wind (out of bounds)
        _TRACK_TURN | (1 << 31),  # ground speed out of bounds
        (0x20 << 48) | _flight_id("TEST42") | 63,  # invalid character
    ]
    random_words = np.random.default_rng(1478).integers(0, 1 << 56, size=128).tolist()
    replies = [_reply(20, word) for word in malformed * 2 + random_words]
    iq = tx.traffic(tx.squitter(0), *replies)
    _, *rows = list(listen_modes.read(iq, MODE_S_RATE, "mode-s"))
    assert len(rows) == len(replies)
    assert all(check == "CRC-24/AP" and "bds" not in fields for _, check, fields in rows)


def test_clear_aviation_surface_cpr_needs_nearby_reference():
    # Even-phase CPR for the invented point (-45, -180); neither fraction alone says which zone.
    surface = _word(56, (1, 5, 7), (6, 12, 44), (13, 13, 1), (14, 20, 32))
    iq = tx.traffic(tx.squitter(surface), tx.squitter(tx.position(1)))
    first, second = [row for _, _, row in listen_modes.read(iq, MODE_S_RATE, "ads-b")]
    assert first.get("speed_kmh") == pytest.approx(37.04), "surface movement missing"
    assert first["surface_angle_deg"] == 90
    assert (first["cpr_lat"], first["cpr_lon"], first["cpr_odd"]) == (0, 0, False)
    assert all("latitude" not in row for row in (first, second))
    (fix, _) = [
        row for _, _, row in listen_modes.read(iq, MODE_S_RATE, "ads-b", reference=(-45, 179.9))
    ]
    assert (fix["latitude"], fix["longitude"], fix["position_format"]) == (-45, -180, "ads-b")


def test_clear_aviation_ads_b_status_and_velocity():
    frames = (
        (4 << 51) | (5 << 48) | _flight_id("TEST42"),
        _word(56, (1, 5, 19), (6, 8, 1), (10, 10, 1), (11, 13, 2), (49, 49, 1), (50, 56, 5)),
        _word(56, (1, 5, 28), (6, 8, 1), (9, 11, 2), (12, 24, 1)),
        _word(56, (1, 5, 28), (6, 8, 2), (9, 15, 0b1010001), (23, 26, 8), (28, 28, 1)),
        _word(
            56,
            (1, 5, 29),
            (6, 7, 1),
            (10, 20, 376),
            (21, 29, 251),
            (47, 47, 1),
            (48, 48, 1),
            (52, 52, 1),
        ),
        _word(56, (1, 5, 29), (6, 7, 1), (9, 9, 1), (10, 20, 251), (48, 48, 1)),
        _word(
            56,
            (1, 5, 31),
            (6, 8, 1),
            (17, 19, 3),
            (20, 20, 1),
            (21, 24, 2),
            (41, 43, 2),
            (44, 44, 1),
            (45, 48, 9),
            (51, 52, 2),
            (55, 55, 1),
        ),
        _word(56, (1, 5, 31), (41, 43, 3), (44, 48, 31), (51, 52, 3)),
    )
    iq = tx.traffic(*(tx.squitter(me) for me in frames))
    identity, velo, emergency, tcas, tgt, fms, op, unknown = [
        fields for _, _, fields in listen_modes.read(iq, MODE_S_RATE, "ads-b")
    ]
    assert identity["callsign"] == "TEST42" and identity.get("emitter_category") == 0xA5
    assert velo["ifr_capable"] and velo["nac_v"] == 2 and velo["geo_minus_baro_ft"] == -100
    assert emergency["squawk"] == "0004" and emergency["emergency_status"] == 2
    assert (tcas["tcas_ara"], tcas["tcas_rac"], tcas["tcas_multiple_threat"]) == (
        0b1010001 << 7,
        8,
        True,
    )
    assert tgt["mcp_altitude_ft"] == 12000 and tgt["qnh_hpa"] == pytest.approx(1000)
    assert tgt["autopilot"] and tgt["approach_mode"] and not tgt["vnav_mode"]
    assert fms["fms_altitude_ft"] == 8000 and "autopilot" not in fms and "qnh_hpa" not in fms
    assert (op["adsb_version"], op["nac_p"], op["nac_v"], op["sil"], op["sil_supplement"]) == (
        2,
        9,
        3,
        2,
        True,
    )
    assert op["nic_a"] and op["nic_c"] and "nic" not in op
    assert (op["aircraft_length_m"], op["aircraft_width_m"]) == (25, 28.5)
    assert "nac_p" not in unknown and "sil" not in unknown


def _air_frame(kind, name="TEST42", *, callsign=True, vector=0):
    frame = bytearray(34 if kind else 18)
    frame[:12] = bytes([kind << 3, 1, 2, 3, 0xE0, 0, 1, 0x80, 0, 1, 5, 0x19])
    frame[12:17] = vector.to_bytes(5, "big")
    if kind:
        alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ "
        chars = [alphabet.index(char) for char in name.ljust(8)]
        for i, group in enumerate(([6, *chars[:2]], chars[2:5], chars[5:])):
            frame[17 + 2 * i : 19 + 2 * i] = sum(
                n * 40 ** (2 - j) for j, n in enumerate(group)
            ).to_bytes(2, "big")
        frame[23:27] = bytes([0b01001011, 0, 0b10010110, 2 if callsign else 0])
    word = bytes(frame) + uat.rs_parity(bytes(frame), 14 if kind else 12)
    # An octet error must not survive in frame_hex.
    word = word[:7] + bytes([word[7] ^ 0x08]) + word[8:]
    return uat._burst(uat.UAT_AIR, word), frame.hex()


def test_clear_aviation_uat_airborne_velocity_and_status():
    vector = _word(40, (4, 4, 1), (5, 14, 41), (16, 25, 31), (26, 26, 1), (27, 27, 1), (28, 36, 3))
    iq, corrected = _air_frame(1, vector=vector)
    ((when, check, fields, *_),) = listen_devices.packets(iq, uat.RATE, "uat")
    assert fields.get("speed_kmh") == pytest.approx(92.6), "UAT position lost decoded groundspeed"
    assert fields["course_deg"] == pytest.approx(143.1301)
    assert (
        fields["north_velocity_kt"],
        fields["east_velocity_kt"],
        fields["vertical_rate_fpm"],
    ) == (-40, 30, -128)
    assert fields["vertical_rate_source"] == "barometric"
    assert fields["callsign"] == "TEST42" and "squawk" not in fields
    assert (
        fields["emitter_category"],
        fields["emergency_status"],
        fields["nac_p"],
        fields["nac_v"],
        fields["sil"],
    ) == (6, 2, 9, 3, 3)
    assert fields["frame_hex"] == corrected
    meta = SimpleNamespace(rate_hz=uat.RATE, start="2000-01-01T00:00:00Z")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)], candidate=SimpleNamespace(centre_hz=978_000_000)
    )
    ((kind, row),) = packet_events(meta, channel, "packet-uat", True, [(when, check, fields)])
    assert kind == "positions"
    position = listen_metadata.normalise(row, "uat", kind)
    assert (position["speed_kmh"], position["course_deg"]) == pytest.approx((92.6, 143.1301))


def test_clear_aviation_uat_ground_aircraft_and_squawk():
    vector = _word(40, (1, 2, 2), (5, 14, 21), (15, 16, 1), (17, 25, 128))
    iq, _ = _air_frame(3, "0421", callsign=False, vector=vector)
    basic, _ = _air_frame(0, vector=_word(40, (1, 2, 1), (5, 14, 101)))
    other, _ = _air_frame(2, "NOTMS", vector=vector)
    rows = list(listen_devices.packets(np.concatenate([iq, basic, other]), uat.RATE, "uat"))
    ground, airborne, aux = [row[2] for row in rows]
    assert ground.get("squawk") == "0421" and "callsign" not in ground
    assert (ground["speed_kmh"], ground["course_deg"]) == pytest.approx((37.04, 90))
    assert airborne["north_velocity_kt"] == 400 and "speed_kmh" not in airborne
    assert all("callsign" not in item and "squawk" not in item for item in (airborne, aux))


@pytest.mark.parametrize("valid", [True, False])
def test_clear_aviation_uat_uplink_does_not_keep_body(valid):
    # An invented ground station fix and a separate application validity flag.
    header = _word(48, (1, 23, 1 << 20), (24, 47, 3 << 21), (48, 48, valid))
    frame = bytearray(432)
    frame[:8] = header.to_bytes(6, "big") + bytes([0x27, 0])
    frame[8:16] = bytes([3, 0, 6, 0x74, 0, 0, 0xAB, 0xCD])
    blocks = [bytes(frame[i : i + 72]) for i in range(0, 432, 72)]
    corrected = [block + uat.rs_parity(block, 20) for block in blocks]
    iq = uat._burst(
        uat.UAT_GROUND, bytes(b for column in zip(*corrected, strict=True) for b in column)
    )
    ((_, _, fields, *_),) = listen_devices.packets(iq, uat.RATE, "uat")
    expected = {
        "type": "uat",
        "variant": "fis-b",
        "slot_id": 7,
        "products": [{"product_id": 413, "segmented": False}],
    }
    if valid:
        expected.update(ground_station_latitude=22.5, ground_station_longitude=135)
    assert fields == expected

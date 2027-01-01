"""Private beacon packets and unverified homing observations."""

from datetime import UTC, datetime

import numpy as np
import pytest

from airsweeper import listen_store
from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut
from airsweeper.synth import satellite as sat


def receive(folder, iq, mode="beacon-406", rate=24000, hz=406025000):
    cut = Cut(
        folder / "absent.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        rate,
        hz,
        0,
        "ci8",
        128,
        len(iq),
        None,
        (),
    )
    batch = decode_channel(cut, hz, iq.astype("c8"), mode, work=folder, channel_rate=rate)
    with listen_store.run(folder / "listen.db", {}) as store:
        for _ in range(2):
            listen_store.save_batch(store, folder, {"path": str(cut.data)}, "key", vars(batch))
        db, _ = store
        assert db.execute("select count(*) from messages").fetchone()[0] == len(
            batch.messages
        ) + len(batch.positions)
        assert db.execute("select count(*) from observations").fetchone()[0] == len(
            batch.observations
        )
        assert [tuple(r) for r in db.execute("select latitude,longitude from positions")] == [
            (r["latitude"], r["longitude"]) for r in batch.positions
        ]
    return batch


@pytest.mark.parametrize("long", [True, False])
def test_private_beacon(tmp_path, long):
    iq = (sat.beacon if long else sat.beacon_short)(np.random.default_rng(7), 2)
    (packet,) = receive(tmp_path, np.pad(iq, (18000, 0))).messages
    data = packet["decoded"]
    assert data["country_code"] == 999 and data["beacon_id"] == sat.BEACON_ID
    assert data["self_test"] and data["variant"] == "test"
    assert ("bch2" in data) == long


@pytest.mark.parametrize(
    ("errors", "recoverable"),
    [
        ((), True),
        ((55,), True),
        ((130,), True),
        ((55, 56, 57, 58), False),
        ((130, 131, 132), False),
    ],
)
def test_location_and_bch(tmp_path, errors, recoverable):
    # User serial, 12 degrees 20 minutes north, 20 degrees 4 minutes west.
    bits = sat.beacon_message(True)
    bits[36:39] = [0, 1, 1]
    bits[85:106] = sat.bits_of(sat.crc(bits[24:85], 0b001101101100111100011, 21), 21)
    bits[106:132] = [int(x) for x in f"10{12:07b}01011{20:08b}0001"]
    bits[132:144] = sat.bits_of(sat.crc(bits[106:132], 0b010100111001, 12), 12)
    for index in errors:
        bits[index] ^= 1
    phase = np.r_[np.zeros(3840), np.repeat(np.outer(2.0 * bits - 1, [1, -1]).ravel(), 30)]
    iq = np.pad(np.exp(1.1j * phase), (4800, 9000))
    batch = receive(tmp_path, iq)
    if not recoverable:
        assert not batch.messages and not batch.positions
    else:
        (row,) = batch.positions
        assert row["latitude"] == pytest.approx(12 + 1 / 3)
        assert row["longitude"] == pytest.approx(-20 - 1 / 15)


@pytest.mark.parametrize("kind", ["down", "up", "narrow", "noise", "steady"])
def test_homing(tmp_path, kind):
    rng = np.random.default_rng(5)
    t = np.arange(96000) / 48000
    f = 1550 - (t * 3 % 1) * (400 if kind == "narrow" else 1200)
    if kind == "up":
        f = 1900 - f
    if kind == "steady":
        f[:] = 800
    iq = 1 + 0.8 * np.cos(2 * np.pi * np.cumsum(f) / 48000)
    if kind == "noise":
        iq = rng.normal(size=len(t))
    batch = receive(tmp_path, iq, "beacon-homing", 48000, 121500000)
    assert bool(batch.observations) == (kind == "down")
    assert not batch.messages and not batch.positions


@pytest.mark.parametrize("mode", ["rs41", "dfm", "m10", "m20"])
def test_radiosonde_complete_json(tmp_path, monkeypatch, mode):
    import json
    import sqlite3
    from contextlib import closing
    from subprocess import CompletedProcess

    from airsweeper.listen import decoder

    sample = {
        "id": "TEST",
        "type": mode.upper(),
        "frame": 1,
        "lat": 1.5,
        "lon": 2.25,
        "sats": 8,
        "temp": 0,
        "alt": 0,
        "aux": {"new_sensor": 0},
        "subframe": "sample",
    }
    second = dict(sample, frame=2, sats=0)
    stream = b"\n".join(
        json.dumps(x).encode() for x in [sample, second, dict(sample, encrypted=True)]
    )

    def run(args, **kwargs):
        assert "--json" in args and kwargs["input"].startswith(b"RIFF")
        assert set(kwargs["env"]) == {"PATH", "HOME"}
        assert kwargs["env"]["HOME"] == kwargs["cwd"]
        return CompletedProcess(args, 0, stdout=stream)

    monkeypatch.setattr(decoder, "run_program", run)
    result = receive(tmp_path, np.zeros(48000), mode, 48000, 403000000)
    assert len(result.positions) == len(result.messages) == 1
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        saved = [
            json.loads(r[0])["decoded"]["telemetry"]
            for r in db.execute("select fields from messages order by id")
        ]
    assert saved == [sample, second]


@pytest.mark.parametrize("mode", ["orbcomm", "inmarsat-c"])
def test_network_packets(mode):
    from airsweeper.listen_space import signalling

    packet = bytearray(
        [0x65, 0, 0, 0, 0, 100] + [0] * 18 if mode == "orbcomm" else [0x7D, 1, 0, 5, 8] + [0] * 9
    )
    # Independently choose the two check octets to make both weighted sums zero.
    packet[-2] = (-sum((len(packet) - i - 1) * v for i, v in enumerate(packet))) % 256
    packet[-1] = (-sum(packet)) % 256
    frame = packet.ljust(600 if mode == "orbcomm" else 640, b"\x00")
    (item,) = signalling(frame, mode)
    assert item.get("frame", item.get("channel_hz")) == (5 if mode == "inmarsat-c" else 137250000)
    frame[3] ^= 1
    assert not list(signalling(frame, mode))
    assert not list(signalling(np.random.default_rng(1).bytes(len(frame) * 100), mode))


def test_satellite_program_settings(tmp_path, monkeypatch):
    import sys

    from airsweeper import listen_space

    monkeypatch.setenv("EXAMPLE_PARENT", "parent only")
    script = """import os
print(os.path.samefile(os.environ["HOME"], "."), "GR_SATELLITES_SUBMIT_TLM" in os.environ,
      "EXAMPLE_PARENT" in os.environ)
"""
    assert listen_space._run([sys.executable, "-c", script], tmp_path) == b"True False False\n"


def test_satellite_telemetry_checks():
    from airsweeper.listen_space import telemetry
    from airsweeper.synth.hdlc import ax25

    raw = ax25("TEST1", "TEST2", 3, 240, b"TEST")
    check, packet = telemetry(raw, [["AX.25 G3RUH", 4800]])
    assert check and packet["text"] == "TEST"
    check, packet = telemetry(raw, [["AX.25", 1200], ["unverified", 1200]])
    assert not check and "frame_hex" not in packet


def test_broadcast_filter_and_errors(tmp_path, monkeypatch):
    import json

    from airsweeper import listen_space
    from airsweeper.listen_readers import ReaderError

    def external(args, work, data=None):
        if args[0] == "iridium-extractor":
            assert "--offline" in args
            return b"test"
        kind = args[args.index("--filter") + 1]
        assert data == b"test" and kind in (
            "IridiumBCMessage",
            "IridiumRAMessage",
            "IridiumMSMessage",
            "IridiumMSGMessage",
            "IridiumSYMessage",
        )
        if kind != "IridiumBCMessage":
            return b""
        return json.dumps(
            {
                "type": "IridiumBCMessage",
                "sv_id": 1,
                "beam_id": 3,
                "slot": 0,
                "timestamp": 100,
                "payload": "omitted",
            }
        ).encode()

    monkeypatch.setattr(listen_space, "_run", external)
    (packet,) = receive(tmp_path, np.zeros(200000), "iridium", 1000000, 1624500000).messages
    assert packet["decoded"] == {
        "type": "iridium",
        "variant": "IBC",
        "sv_id": 1,
        "beam_id": 3,
        "slot": 0,
    }
    monkeypatch.delenv("SATDUMP_PICTURES", raising=False)
    with pytest.raises(ReaderError, match="SATDUMP_PICTURES"):
        list(listen_space.read(np.zeros(100), 1000000, "lrpt"))


def test_satdump_requires_frames_for_images(tmp_path, monkeypatch):
    import base64

    from airsweeper import listen_space

    folder = tmp_path / "pictures"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("SATDUMP_PICTURES", str(folder))
    monkeypatch.delenv("SATDUMP_WEATHER", raising=False)
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )

    data = np.random.default_rng(11).integers(0, 256, (12, 223))
    words = np.concatenate([data, sat.reed_solomon(data)], axis=1).astype("u1")
    marker = bytes.fromhex("1acffc1d")
    valid = b"".join(marker + frame.T.tobytes() for frame in words.reshape(3, 4, 255))
    png = image

    def external(args, work):
        (work / "scene.png").write_bytes(png)
        (work / "test.cadu").write_bytes(frames)

    monkeypatch.setattr(listen_space, "_run", external)
    for sample in ((marker + bytes(1020)) * 3, valid[:2048], valid[:-1] + bytes([valid[-1] ^ 1])):
        frames = sample
        (observation,) = listen_space.read(np.zeros(100), 1000000, "lrpt")
        assert not observation[1] and observation[2]["certainty"] == "measured"
        assert (folder / observation[2]["image"]).read_bytes() == image
        for path in folder.iterdir():
            path.unlink()
    frames = valid
    for damaged in (image[:24], image[:-12], image[:41] + bytes([image[41] ^ 1]) + image[42:]):
        png = damaged
        assert not list(listen_space.read(np.zeros(100), 1000000, "lrpt"))
        assert not list(folder.iterdir())
    png = image
    (row,) = receive(tmp_path, np.zeros(100), "lrpt", 1000000, 137100000).messages
    assert "Reed-Solomon" in row["check"]
    assert (folder / row["decoded"]["image"]).read_bytes() == image


@pytest.mark.parametrize("narrow", [False, True])
def test_usp_checked_inner_frame(tmp_path, monkeypatch, narrow):
    from airsweeper import listen_space
    from airsweeper.synth.hdlc import ax25

    raw = ax25("TEST1", "TEST2", 3, 240, b"TEST")
    calls = []

    def external(args, work, data=None):
        if args[0] != "gr_satellites":
            return b'[["USP",1200],["USP",9600]]'
        calls.append(args)
        path = work / "result.kiss"
        if narrow and len(calls) == 1:
            path.touch()
        else:
            path.write_bytes(b"\xc0\x00" + raw + b"\xc0")

    monkeypatch.setattr(listen_space, "_run", external)
    monkeypatch.setenv("SATELLITE_NORAD", "1")
    batch = receive(tmp_path, np.ones(64000), mode="sat-telemetry", rate=64000)
    (row,) = batch.messages
    assert row["check"] == "USP Reed-Solomon"
    assert row["decoded"]["framing"] == "USP"
    assert "speed" not in row["decoded"]
    assert len(calls) == 1 + narrow
    if narrow:
        assert calls[-1][-3:] == ["--deviation", "300", "--use_agc"]
    for payload, profile in (
        (b"short", [["USP", 1200]]),
        (raw, [["USP", 1200], ["AX.25", 9600]]),
    ):
        check, result = listen_space.telemetry(payload, profile)
        assert not check and "frame_hex" not in result


def test_iridium_ira_broadcast_fields(tmp_path, monkeypatch):
    import json

    from airsweeper import listen_space

    def external(args, work, data=None):
        if args[0] == "iridium-extractor":
            return b"RAW: test"
        kind = args[args.index("--filter") + 1]
        if kind == "IridiumBCMessage":
            return json.dumps(
                {"type": "IridiumBCMessage", "sv_id": 7, "beam_id": 12, "slot": 1, "timestamp": 120}
            ).encode()
        if kind != "IridiumRAMessage":
            return b""
        return b"\n".join(
            [
                json.dumps(
                    {
                        "type": "IridiumRAMessage",
                        "ra_sat": 19,
                        "ra_cell": 25,
                        "ra_int": 11,
                        "ra_ts": 0,
                        "ra_bc_sb": 9,
                        "ra_lat": 51.5,
                        "ra_lon": -0.25,
                        "ra_alt": 7158.137,
                        "timestamp": 150,
                        "paging": [{"tmsi": 12345}],
                    }
                ).encode(),
                # Bad coordinates or clock and explicit protection must never reach storage.
                *(
                    json.dumps(
                        {
                            "type": "IridiumRAMessage",
                            "ra_sat": 19,
                            "ra_cell": 25,
                            "ra_int": 11,
                            "ra_ts": 0,
                            "ra_bc_sb": 9,
                            "ra_lat": 0.0,
                            "ra_lon": 0.0,
                            "timestamp": 160,
                            **bad,
                        }
                    ).encode()
                    for bad in (
                        {"ra_lat": 120.0},
                        {"ra_lat": 10**400},
                        {"ra_lon": float("nan")},
                        {"timestamp": 10**400},
                        {"timestamp": float("inf")},
                        {"protected": True},
                    )
                ),
            ]
        )

    monkeypatch.setattr(listen_space, "_run", external)
    batch = receive(tmp_path, np.zeros(200000), "iridium", 1000000, 1624500000)
    rows = batch.messages
    assert len(rows) == 1 and rows[0]["decoded"]["variant"] == "IBC"
    [ira] = batch.positions
    assert ira["check"] == "IRA BCH and parity"
    assert ira["decoded"] == {
        "type": "iridium",
        "variant": "IRA",
        "sv_id": 19,
        "beam_id": 25,
        "ra_int": 11,
        "ra_ts": 0,
        "ra_bc_sb": 9,
        "latitude": 51.5,
        "longitude": -0.25,
        "geocentric_radius_km": 7158.137,
    }


def test_ccsds_profile_keeps_measured_frame_bytes():
    from airsweeper.listen_space import telemetry

    raw = bytes.fromhex("000102030405060708090a0b")
    # A SatYAML profile is not an independent check on a KISS payload, but
    # clear CubeSat CCSDS frames keep their bytes as a measured observation.
    for payload, profile in (
        (raw, [["CCSDS Reed-Solomon", 9600]]),
        (raw, [["CCSDS Concatenated", 9600]]),
        (raw, [["CCSDS Uncoded", 9600]]),
        (raw, [["CCSDS Reed-Solomon", 9600], ["CCSDS Uncoded", 9600]]),
        (b"\x00\x01\x02", [["CCSDS Reed-Solomon", 9600]]),
    ):
        check, packet = telemetry(payload, profile)
        assert check is None and packet["frame_hex"] == payload.hex()
        assert packet["certainty"] == "measured" and packet["octets"] == len(payload)
    check, packet = telemetry(raw, [["USP", 1200], ["AX.25", 9600]])
    assert check is None and "frame_hex" not in packet


def _orbcomm_checked(packet):
    packet = bytearray(packet)
    packet[-2] = (
        -sum((len(packet) - index - 1) * value for index, value in enumerate(packet))
    ) % 256
    packet[-1] = (-sum(packet)) % 256
    return bytes(packet)


def test_orbcomm_ephemeris_and_gateway():
    from airsweeper.listen_space import signalling

    # Satellite ephemeris: 24-byte frame with the 20-bit values in OrbcommPlotter order.
    satellite, week, time_of_week = 5, 300, 123456
    values = [100000, 200000, 300000, 400000, 500000, 600000]
    packed = "".join(f"{value:020b}" for value in values)
    reversed_packet = (
        bytes((0x1F, satellite))
        + week.to_bytes(2, "big")
        + time_of_week.to_bytes(3, "big")
        + bytes(int(packed[index : index + 8], 2) for index in range(0, 120, 8))
    )
    packet = bytearray(24)
    packet[0] = reversed_packet[0]
    packet[1] = reversed_packet[1]
    packet[2:22] = reversed_packet[2:22][::-1]
    frame = _orbcomm_checked(packet).ljust(600, b"\x00")
    (ephemeris,) = signalling(frame, "orbcomm")
    assert ephemeris["variant"] == "ephemeris"
    assert ephemeris["frame_hex"] == _orbcomm_checked(packet).hex()
    assert ephemeris["satellite"] == satellite
    assert ephemeris["week"] == ephemeris["week_number"] == week
    assert ephemeris["time_of_week"] == time_of_week
    assert ephemeris["x_km"] != 0 and ephemeris["y_km"] != 0 and ephemeris["z_km"] != 0
    assert -90 <= ephemeris["latitude"] <= 90
    assert -180 <= ephemeris["longitude"] <= 180
    assert "height_km" in ephemeris

    # Network announcement / gateway packet.
    gateway = _orbcomm_checked(bytearray([0x65, 0xA8, 0xF9, 5, 0, 100, 0x30] + [0] * 17))
    (sync,) = signalling(gateway.ljust(600, b"\x00"), "orbcomm")
    assert sync["variant"] == "sync"
    assert sync["satellite"] == sync["gateway"] == 5
    assert sync["channel_hz"] == 137250000
    assert sync["frame_counter"] == 3

    # Network control gateway bytes and a corrupt frame.
    network = _orbcomm_checked(bytearray([0x1D, 7, 0x42] + [0] * 9))
    (row,) = signalling(network.ljust(600, b"\x00"), "orbcomm")
    assert row["variant"] == "network" and row["gateway"] == 7 and row["status_hex"] == "42"
    damaged = bytearray(gateway)
    damaged[3] ^= 1
    assert not list(signalling(damaged.ljust(600, b"\x00"), "orbcomm"))


def _orbcomm_message(text):
    packet = bytearray(12)
    packet[0] = 0x1A
    packet[1] = 7
    packet[2] = 0x80
    packet[3:10] = text.encode().ljust(7, b" ")
    return _orbcomm_checked(packet)


def test_orbcomm_short_ephemeris_keeps_following_message():
    from airsweeper.listen_space import signalling

    x_km, y_km, z_km, seconds = 1000.0, 2000.0, 3000.0, 123

    def q(value):
        return round(value * 64) & 0xFFFFF

    packed = q(x_km) | (q(y_km) << 20) | (q(z_km) << 40) | ((seconds & 0xFFF) << 60)
    short = bytearray(12)
    short[0] = 0x1F
    short[1:10] = packed.to_bytes(9, "little")
    ephemeris = _orbcomm_checked(short)
    message = _orbcomm_message("EXAMPLE")

    frame = (ephemeris + message).ljust(600, b"\x00")
    rows = list(signalling(frame, "orbcomm"))
    assert [row["variant"] for row in rows] == ["ephemeris", "message"]
    eph, msg = rows
    assert eph["frame_hex"] == ephemeris.hex()
    assert (eph["x_km"], eph["y_km"], eph["z_km"], eph["seconds"]) == (
        x_km,
        y_km,
        z_km,
        seconds,
    )
    assert "week" not in eph and "satellite" not in eph
    assert msg["frame_hex"] == message.hex()
    assert msg["text"] == "EXAMPLE"


def test_orbcomm_long_ephemeris_stays_one_packet():
    from airsweeper.listen_space import signalling

    satellite, week, time_of_week = 5, 300, 123456
    values = [100000, 200000, 300000, 400000, 500000, 600000]
    packed = "".join(f"{value:020b}" for value in values)
    reversed_packet = (
        bytes((0x1F, satellite))
        + week.to_bytes(2, "big")
        + time_of_week.to_bytes(3, "big")
        + bytes(int(packed[index : index + 8], 2) for index in range(0, 120, 8))
    )
    packet = bytearray(24)
    packet[0] = reversed_packet[0]
    packet[1] = reversed_packet[1]
    packet[2:22] = reversed_packet[2:22][::-1]
    long_packet = _orbcomm_checked(packet)
    message = _orbcomm_message("AFTER")
    frame = (long_packet + message).ljust(600, b"\x00")

    rows = list(signalling(frame, "orbcomm"))
    assert [row["variant"] for row in rows] == ["ephemeris", "message"]
    ephemeris, msg = rows
    assert ephemeris["frame_hex"] == long_packet.hex()
    assert ephemeris["satellite"] == satellite
    assert ephemeris["week"] == week
    assert ephemeris["time_of_week"] == time_of_week
    assert "seconds" not in ephemeris
    assert msg["frame_hex"] == message.hex()
    assert msg["text"] == "AFTER"


def test_iridium_clear_messaging_and_system_info(tmp_path, monkeypatch):
    import json

    from airsweeper import listen_space

    def external(args, work, data=None):
        if args[0] == "iridium-extractor":
            assert "--offline" in args
            return b"test"
        kind = args[args.index("--filter") + 1]
        assert "-p" not in args and data == b"test"
        if kind == "IridiumMSMessage":
            return b"\n".join(
                json.dumps(row).encode()
                for row in (
                    {
                        "type": "IridiumMSMessage",
                        "timestamp": 100,
                        "pkt_csum_ok": True,
                        "block": 1,
                        "frame": 2,
                        "bch_blocks": 4,
                        "msg_trailer": 1,
                        "fill": 0,
                        "msg_ric": 123,
                        "msg_format": 5,
                        "msg_seq": 7,
                        "msg_ctr": 1,
                        "msg_ctr_max": 1,
                        "msg_checksum": 34,
                        "pkt_csum": 99,
                        "group": "A",
                        "msg_ascii": "INVENTED[3]",
                        "fixederrs": 1,
                        "payload": "omitted",
                    },
                    {
                        "type": "IridiumMSMessage",
                        "timestamp": 110,
                        "pkt_csum_ok": False,
                        "msg_ascii": "BAD",
                    },
                )
            )
        if kind == "IridiumSYMessage":
            return json.dumps(
                {
                    "type": "IridiumSYMessage",
                    "timestamp": 200,
                    "ft": 7,
                    "lcw_ft": 0,
                    "lcw_code": 0,
                    "sync": [1, 2, 3],
                    "lcw2": "0101",
                    "lcw3": "1" * 21,
                    "fixederrs": 2,
                }
            ).encode()
        return b""

    monkeypatch.setattr(listen_space, "_run", external)
    batch = receive(tmp_path, np.zeros(400000), "iridium", 1000000, 1624500000)
    by_variant = {row["decoded"]["variant"]: row for row in batch.messages}
    assert set(by_variant) == {"IMS", "ISY"}
    ims = by_variant["IMS"]
    assert ims["check"] == "IMS BCH and parity"
    assert ims["decoded"]["text"] == "INVENTED"
    assert ims["decoded"]["ric"] == 123 and ims["decoded"]["group"] == "A"
    assert ims["decoded"]["pkt_csum"] == 99
    isy = by_variant["ISY"]
    assert isy["check"] == "ISY BCH and parity"
    assert isy["decoded"]["lcw3"] == "1" * 21 and isy["decoded"]["sync"] == [1, 2, 3]
    assert "payload" not in ims["decoded"] and "fixederrs" not in isy["decoded"]

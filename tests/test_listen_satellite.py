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
        assert data == b"test" and kind in ("IridiumBCMessage", "IridiumRAMessage")
        if kind == "IridiumRAMessage":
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
        assert not list(folder.iterdir())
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


def _fletcher16(body: bytes) -> bytes:
    packet = bytearray(body) + bytearray(2)
    packet[-2] = (-sum((len(packet) - i - 1) * v for i, v in enumerate(packet))) % 256
    packet[-1] = (-sum(packet)) % 256
    return bytes(packet)


def test_orbcomm_ephemeris_and_uplink_packets():
    from airsweeper.listen_space import signalling

    # Build a synthetic 24-byte ORBCOMM 0x1F ephemeris packet (E80050015-Rev F).
    # Choose ECEF near equator/prime meridian at ~770 km LEO altitude (r ~= 7,150,000 m).
    max_r, max_v, scale = 8378155.0, 7700.0, 1048576.0
    x_raw = round((7_150_000.0 + max_r) * scale / (2.0 * max_r))
    y_raw = round((0.0 + max_r) * scale / (2.0 * max_r))
    z_raw = round((0.0 + max_r) * scale / (2.0 * max_r))
    vx_raw = round((0.0 + max_v) * scale / (2.0 * max_v))
    vy_raw = round((7450.0 + max_v) * scale / (2.0 * max_v))
    vz_raw = round((0.0 + max_v) * scale / (2.0 * max_v))
    packed_120 = 0
    for val in (vz_raw, vy_raw, vx_raw, z_raw, y_raw, x_raw):
        packed_120 = (packed_120 << 20) | (val & 0xFFFFF)
    body_rev = (
        (2345).to_bytes(2, "big") + (123456).to_bytes(3, "big") + packed_120.to_bytes(15, "big")
    )
    ephem = _fletcher16(bytes([0x1F, 12]) + body_rev[::-1])
    uplink = _fletcher16(bytes([0x1B, 0x32]) + bytes.fromhex("1122334455667788"))
    # Fill packet (0x1E) with valid checksum is a near-miss that must stay ignored.
    fill = _fletcher16(bytes([0x1E, 0x00]) + bytes(8))
    frame = (ephem + uplink + fill).ljust(600, b"\x00")

    rows = list(signalling(frame, "orbcomm"))
    assert len(rows) == 2
    e_row, u_row = rows
    assert e_row["variant"] == "ephemeris"
    assert e_row["scid"] == 12
    assert e_row["gps_week"] == 2345
    assert e_row["gps_tow_s"] == 123456
    assert e_row["ecef_x_m"] == pytest.approx(7_150_000.0, abs=25.0)
    assert e_row["ecef_vy_m_s"] == pytest.approx(7450.0, abs=0.1)
    assert e_row["latitude"] == pytest.approx(0.0, abs=0.05)
    assert e_row["longitude"] == pytest.approx(0.0, abs=0.05)
    assert e_row["altitude_m"] == pytest.approx(771_863.0, abs=50.0)
    assert e_row["frame_hex"] == ephem.hex()
    assert u_row == {
        "type": "orbcomm",
        "variant": "uplink info",
        "list_index": 2,
        "list_total": 3,
        "frame_hex": uplink.hex(),
    }

    # Damaged: 1-bit flip fails Fletcher-16.
    damaged_ephem = bytearray(ephem)
    damaged_ephem[5] ^= 1
    damaged_uplink = bytearray(uplink)
    damaged_uplink[3] ^= 1
    assert not list(
        signalling((bytes(damaged_ephem) + bytes(damaged_uplink)).ljust(600, b"\x00"), "orbcomm")
    )

    # Near-miss: out-of-range GPS TOW (>= 604800) or truncated 0x1F at end of minor frame.
    bad_tow_body = (
        (2345).to_bytes(2, "big") + (700000).to_bytes(3, "big") + packed_120.to_bytes(15, "big")
    )
    bad_tow = _fletcher16(bytes([0x1F, 12]) + bad_tow_body[::-1])
    assert not list(signalling(bad_tow.ljust(600, b"\x00"), "orbcomm"))
    assert not list(signalling((b"\x00" * 588) + ephem[:12], "orbcomm"))

    # Noise: random 600-byte frames produce no matches.
    assert not list(signalling(np.random.default_rng(19).bytes(600 * 100), "orbcomm"))


def test_inmarsat_c_egc_packets():
    from airsweeper.listen_space import signalling

    bulletin = _fletcher16(bytes([0x7D, 2, 0, 12, 8]) + bytes(7))
    # SafetyNET double-header part 1 (0xB1), service 0x31 (NAVAREA, 4-byte addr), priority 1 (safety), IA5 text.
    text_bytes = b"INVENTED NAV WARNING"
    egc_body = (
        bytes([0x31, (1 << 7) | (1 << 5) | 2, 0x12, 0x34, 1, 0, 0x01, 0x02, 0x03, 0x04])
        + text_bytes
    )
    egc_pkt = _fletcher16(bytes([0xB1, len(egc_body) + 2]) + egc_body)
    # FleetNET single-header (0xB0), service 0x02 (5-byte addr), priority 0 (routine), IA5 text.
    fleet_body = bytes([0x02, 0x00, 0x00, 0x09, 1, 0, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE]) + b"FLEET TEST"
    fleet_pkt = _fletcher16(bytes([0xB0, len(fleet_body) + 2]) + fleet_body)

    frame = (bulletin + egc_pkt + fleet_pkt).ljust(640, b"\x00")
    rows = list(signalling(frame, "inmarsat-c"))
    assert len(rows) == 2
    assert rows[0]["variant"] == "bulletin" and rows[0]["frame"] == 12
    assert rows[1]["variant"] == "SafetyNET"
    assert rows[1]["descriptor"] == "0xB1"
    assert rows[1]["service"] == 0x31
    assert rows[1]["priority"] == 1
    assert rows[1]["continuation"] is True
    assert rows[1]["repetition"] == 2
    assert rows[1]["message_sequence"] == 0x1234
    assert rows[1]["packet_sequence"] == 1
    assert rows[1]["address_hex"] == "01020304"
    assert rows[1]["content"] == "INVENTED NAV WARNING"
    assert rows[1]["frame_hex"] == egc_pkt.hex()
    assert rows[1]["certainty"] == "measured"
    # Subscriber groups, chart corrections and group provisioning are not public.
    for service in (0x02, 0x72, 0x33):
        body = bytes([service]) + fleet_body[1:]
        assert not list(
            signalling(
                _fletcher16(bytes([0xB0, len(body) + 2]) + body).ljust(640, b"\x00"), "inmarsat-c"
            )
        )
    for presentation in (1, 7, 255):
        body = egc_body[:5] + bytes([presentation]) + egc_body[6:]
        assert not list(
            signalling(
                _fletcher16(bytes([0xB1, len(body) + 2]) + body).ljust(640, b"\x00"), "inmarsat-c"
            )
        )

    # Damaged: flipped bit in EGC text rejected.
    bad_egc = bytearray(egc_pkt)
    bad_egc[-4] ^= 1
    assert [
        r["variant"]
        for r in signalling((bulletin + bytes(bad_egc)).ljust(640, b"\x00"), "inmarsat-c")
    ] == ["bulletin"]

    # Near-miss: zero checksum (0x0000), unknown service 0x7F, or truncated address rejected.
    zero_crc = bytes([0xB1, len(egc_body) + 2]) + egc_body + b"\x00\x00"
    bad_svc_body = bytes([0x7F, 0x00, 0x00, 0x01, 1, 0, 1, 2, 3]) + b"BAD"
    bad_svc = _fletcher16(bytes([0xB1, len(bad_svc_body) + 2]) + bad_svc_body)
    short_body = bytes([0x04, 0x00, 0x00, 0x01, 1, 0, 1, 2])  # service 0x04 needs 7-byte addr
    short_pkt = _fletcher16(bytes([0xB1, len(short_body) + 2]) + short_body)
    for bad in (zero_crc, bad_svc, short_pkt):
        assert not list(signalling(bad.ljust(640, b"\x00"), "inmarsat-c"))

    # Noise: random 640-byte frames yield nothing.
    assert not list(signalling(np.random.default_rng(23).bytes(640 * 100), "inmarsat-c"))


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
        assert kind == "IridiumRAMessage"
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
    [ira] = batch.observations
    assert ira["check"] is None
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
        "certainty": "measured",
        "wire_check": "IRA BCH and parity",
    }


def test_inmarsat_c_private_boundary(tmp_path, monkeypatch, capsys):
    import json
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from airsweeper import cli, listen_space
    from airsweeper.synth.scene import write_scene

    token = "INVENTED DISTRESS NOTICE"
    body = bytes([0x31, 0x20, 0, 1, 1, 0, 0, 0, 0, 1]) + token.encode()
    packet = _fletcher16(bytes([0xB1, len(body) + 2]) + body)
    bulletin = _fletcher16(bytes([0x7D, 2, 0, 12, 8]) + bytes(7))
    payload = (bulletin + packet).ljust(640, b"\x00")
    tools = []

    def decoder(args, work, data=None):
        assert args[:2] == ["satdump", "module"]
        tools.append(args[2])
        if args[2] == "psk_demod":
            (work / "signal.soft").touch()
        else:
            assert args[2] == "inmarsat_stdc_decoder"
            (work / "frames.frm").write_bytes(payload)

    monkeypatch.setattr(listen_space, "_run", decoder)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    work = tmp_path / "recordings"
    centre = 1537700000
    rate = 12000
    signal = np.exp(2j * np.pi * np.arange(rate) / 16)
    write_scene(work, "invented-stdc", signal, centre, rate)
    store = tmp_path / "listen.db"
    listen = [
        "listen",
        "1537.7",
        "--mode",
        "inmarsat-c",
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(store),
    ]
    assert cli.main(listen) == 1 and not store.exists() and not tools
    assert token not in "".join(capsys.readouterr())
    assert cli.main([*listen, "--save-data"]) == 0
    assert token not in "".join(capsys.readouterr())
    with closing(sqlite3.connect(store)) as db:
        [(document,)] = db.execute("select fields from observations")
        row = json.loads(document)
        assert row["check"] is None and row["decoded"]["certainty"] == "measured"
        assert row["decoded"]["content"] == token
        assert row["decoded"]["frame_hex"] == packet.hex()
    tools.clear()
    dest = tmp_path / "summary"
    assert (
        cli.main(
            [
                "harvest",
                "--jobs",
                "1",
                "--data",
                str(dest),
                "--channel",
                f"{centre}:4500:packet-inmarsat-c",
                str(work),
            ]
        )
        == 0
    )
    assert tools == ["psk_demod", "inmarsat_stdc_decoder"]
    assert token not in "".join(capsys.readouterr())
    with closing(sqlite3.connect(dest / "harvest.db")) as db:
        for table in ("messages", "observations"):
            assert not db.execute(f"select fields from {table}").fetchall()
    assert token.encode() not in (dest / "harvest.db").read_bytes()
    assert packet.hex().encode() not in (dest / "harvest.db").read_bytes()


def test_ccsds_profile_alone_does_not_verify_payload():
    from airsweeper.listen_space import telemetry

    raw = bytes.fromhex("000102030405060708090a0b")
    # A SatYAML profile is not an independent check on a KISS payload.
    for payload, profile in (
        (raw, [["CCSDS Reed-Solomon", 9600]]),
        (raw, [["CCSDS Concatenated", 9600]]),
        (raw, [["CCSDS Uncoded", 9600]]),
        (raw, [["CCSDS Reed-Solomon", 9600], ["CCSDS Uncoded", 9600]]),
        (b"\x00\x01\x02", [["CCSDS Reed-Solomon", 9600]]),
    ):
        check, packet = telemetry(payload, profile)
        assert check is None and "frame_hex" not in packet

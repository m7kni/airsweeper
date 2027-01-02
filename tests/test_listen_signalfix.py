"""Invented clear reports through the listen channel, CLI and storage boundary."""

import json
import sqlite3
from contextlib import closing
from functools import reduce
from operator import xor

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import cli, listen, listen_dmr_data, listen_sensors
from airsweeper.synth import hdlc, pulses, srd
from airsweeper.synth.dstar import channel as dstar_channel
from airsweeper.synth.scene import write_scene
from airsweeper.synth.tetra import make_down
from tests.test_listen_amateur import _decode
from tests.test_listen_sonde_cli import _program
from tests.test_listen_tones import channel


def _tetra(error=0):
    lip = f"000010100000{'1' * 25}{1:024b}{error:03b}{12:07b}{4:04b}{0:09b}"
    sds = f"00000100100111101{123:024b}11{len(lip):011b}{lip}0"
    size = (40 + len(sds) + 7) // 8
    bits = f"0010000{size:06b}001{42:024b}{sds}"
    data = np.array([int(bit) for bit in bits.ljust(268, "0")], np.uint8)
    return resample_poly(make_down(np.random.default_rng(8), 2, broadcast=data), 2, 3)


def test_tetra_lip(tmp_path):
    batch = _decode(tmp_path, _tetra(), "tetra-bsch", 48000)
    assert batch.positions, "missing checked TETRA LIP position"
    for row in batch.positions:
        assert row["format"] == "tetra-lip"
        assert (row["latitude"], row["longitude"]) == (180 / 2**24, -360 / 2**25)
    assert not _decode(tmp_path, _tetra(error=7), "tetra-bsch", 48000).positions


@pytest.mark.parametrize(
    "kind,payload,expected",
    [
        (9, b"\x6b\x07\x31\x2a", {"interval_s": 42}),
        (13, b"\x73\x07\x56\x2a", {"course_deg": 84}),
        (13, b"\x01\x81\x00\x56\x2a", {"course_deg": 84}),
    ],
)
def test_lrrp_fields(kind, payload, expected):
    fields = listen_dmr_data.udp(4001, bytes([kind, len(payload)]) + payload)
    assert "undecoded" not in fields, fields
    assert {key: fields[key] for key in expected} == expected
    cut = payload[:1]
    assert "undecoded" in listen_dmr_data.udp(4001, bytes([kind, len(cut)]) + cut)


def test_lrrp_new_tags():
    def document(kind, fields):
        return bytes([kind, len(fields)]) + fields

    assert listen_dmr_data.lrrp(document(9, b"\x01\x81\x00"))["global_uintvar"] == 128
    assert listen_dmr_data.lrrp(document(9, b"\x65\x07"))["level_confidence"] == 7
    assert listen_dmr_data.lrrp(document(13, b"\x65\x07"))["level_confidence"] == 7
    assert listen_dmr_data.lrrp(document(13, b"\x6b\x09"))["unknown_uint8"] == 9
    assert listen_dmr_data.lrrp(document(13, b"\x73\x05"))["require_level_confidence"] == 5


def test_impres_battery():
    assert listen_dmr_data.udp(4012, b"\x04\x34\x12\x01\x01\x02") == {
        "application": "Motorola battery",
        "action": "query",
        "request_id": 0x1234,
        "battery_data": "dynamic",
    }
    for length in (91, 92):
        reply = bytearray(length)
        reply[:4] = b"\x05\x34\x12\x00"
        reply[38:42] = b"\xe0\x01\x80\x16"  # 4.935 V and 22.5 C
        reply[-1] = 72
        decoded = listen_dmr_data.udp(49152, bytes(reply), source=4012)
        assert decoded["request_id"] == 0x1234 and decoded["result_code"] == 0
        values = {row["name"]: (row["value"], row["unit"]) for row in decoded["measurements"]}
        assert values["battery_charge"] == (72, "%")
        assert values["battery_voltage"][0] == pytest.approx(4.935)
        assert values["battery_temperature"] == (22.5, "C")
        assert "undecoded" in listen_dmr_data.udp(4012, bytes(reply[:90]))

    reply = bytearray(112)
    reply[:4] = b"\x05\x34\x12\x00"
    reply[4:10] = bytes([1, 2, 3, 4, 5, 6])
    reply[10] = 3  # Li-ion
    reply[11:18] = b"KIT-123"
    reply[23] = 4  # 100 mAh rated
    reply[24] = 0x12  # software 1.2
    reply[25:27] = (25292).to_bytes(2, "little")  # 2024-05-06 after one rotation
    reply[27:29] = (678).to_bytes(2, "little")  # 123 after one rotation and 0xD8
    dynamic = reply[31:]
    dynamic[0:2] = (1000).to_bytes(2, "little")
    dynamic[2] = 20
    dynamic[3] = 197  # 10 after one rotation and 0xD8
    dynamic[28:30] = b"\xe0\x01"
    dynamic[30] = 0x40
    dynamic[31] = 22
    dynamic[32:34] = (100).to_bytes(2, "little")
    dynamic[34:36] = (20).to_bytes(2, "little")
    dynamic[80] = 55
    reply[31:] = dynamic
    decoded = listen_dmr_data.udp(49152, bytes(reply), source=4012)
    assert decoded["battery_serial"] == "060504030201"
    assert decoded["chemistry"] == "Li-ion" and decoded["kit_number"] == "KIT-123"
    assert decoded["software_version"] == 1.2
    assert decoded["manufacture_date"] == "2024-05-06"
    assert decoded["day_of_initial_use"] == 123
    values = {row["name"]: (row["value"], row["unit"]) for row in decoded["measurements"]}
    assert values["rated_capacity"] == (100, "mAh")
    assert values["battery_remaining_capacity"] == (976, "mAh")
    assert values["battery_potential_capacity"] == (488, "mAh")
    assert values["battery_cycle_count"] == (100, "cycles")
    assert values["battery_charge"] == (55, "%")


def _aprs(info):
    # A valid AX.25 FCS on the air, not a mock of the decoded packet.
    bits = hdlc.frame(hdlc.ax25("APZTST", "TEST1", 3, 240, info))
    stream = np.concatenate((np.tile(hdlc.FLAG, 24), bits, np.tile(hdlc.FLAG, 6)))
    return np.pad(hdlc.bell202(np.random.default_rng(6), stream), 6000).astype("c8")


def test_aprs_extensions(tmp_path):
    body = b'!0100.00S/00200.00W-090/010/A=001000|!(!"!#|!W12!'
    batch = _decode(tmp_path, _aprs(body), "ax25", 48000)
    (fix,) = batch.positions
    fields = fix["decoded"]
    assert (fix["latitude"], fix["longitude"]) == pytest.approx((-1 - 0.001 / 60, -2 - 0.002 / 60))
    assert (fields["speed_kmh"], fields["course_deg"], fields["altitude_m"]) == (18.52, 90, 304.8)
    assert fields["report"]["telemetry"] == {"sequence": 7, "analogue": [1, 2]}
    assert {item["name"]: item["value"] for item in fields["measurements"]}["telemetry_2"] == 2
    weather = _decode(
        tmp_path, _aprs(b"!0100.00S/00200.00W_123/004g005t010h80"), "ax25", 48000
    ).positions[0]["decoded"]
    assert {item["name"]: item["value"] for item in weather["measurements"]}["temperature"] == 10
    assert "speed_kmh" not in weather and "course_deg" not in weather
    phg = _decode(tmp_path, _aprs(b"!0100.00S/00200.00W-PHG5130"), "ax25", 48000).positions[0]
    assert phg["decoded"]["report"]["phg"] == "5130"


def _partial(mode):
    rng = np.random.default_rng(31)
    if mode == "toyota-tpms":
        return channel(srd.toyota(rng, shared=True, bad=True, inverse=True), 2), 480000, False
    if mode == "x3d":
        frame = srd.x3d_frame(rng, 1)
        frame[-1] ^= 1
        bits = srd._bits([0xAA] * 4 + [0x81, 0x69, 0x96, 0x7E, *srd.ccitt_whitened(frame)])
        return channel(srd.gfsk(bits, 20, 800000, 80000, 0), 2), 800000, False
    iq, rate = pulses.ppm(None, 40, 5, word=0x3144625462)
    return iq.astype("c8"), rate, None


@pytest.mark.parametrize(
    "mode,reason",
    [("toyota-tpms", "check_failed"), ("x3d", "check_failed"), ("eurochron", "repeat_only")],
)
def test_partial_message(tmp_path, monkeypatch, mode, reason):
    from types import SimpleNamespace

    monkeypatch.setattr(listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=b""))
    iq, rate, verdict = _partial(mode)
    batch = _decode(tmp_path, iq, mode, rate)
    assert batch.messages, "partial packets did not reach the message envelope"
    assert not batch.positions and not batch.observations
    for row in batch.messages:
        assert row["passed"] is verdict and row.get("check") is None
        assert row["partial_decode"]["reason"] == reason
        assert "partial_decode" not in row["decoded"]


def _cli_database(tmp_path, iq, mode):
    if iq is not None:
        write_scene(tmp_path / "recordings", "example", iq, 440000000, 48000)
    db = tmp_path / "out" / "listen.db"
    args = ["listen", "440", "--mode", mode, "--data", str(tmp_path), "--save-data"]
    assert cli.main([*args, "--out", str(db.parent), "--database", str(db)]) == 0
    return db


@pytest.mark.parametrize(
    "mode,version,prior",
    [
        pytest.param("tetra-bsch", "13", None, id="tetra-bsch-13-from-unversioned"),
        pytest.param("tetra-bsch", "13", 12, id="tetra-bsch-13-from-v12"),
        pytest.param("fusion-data", "4", None, id="fusion-data-4-from-unversioned"),
        pytest.param("aprs", "8", None, id="aprs-8-from-unversioned"),
        pytest.param("aprs", "8", 4, id="aprs-8-from-v4"),
        pytest.param("aprs", "8", 5, id="aprs-8-from-v5"),
        pytest.param("aprs", "8", 6, id="aprs-8-from-v6"),
        pytest.param("aprs", "8", 7, id="aprs-8-from-v7"),
        pytest.param("dmr-data", "17", None, id="dmr-data-17"),
        pytest.param("il2p", "5", None, id="il2p-5"),
        pytest.param("fx25", "5", None, id="fx25-5"),
        pytest.param("dstar-data", "5", None, id="dstar-data-5"),
    ],
)
def test_reader_checkpoint_upgrade(tmp_path, monkeypatch, mode, version, prior):
    monkeypatch.setenv("HOME", str(tmp_path))
    if mode == "tetra-bsch":
        iq = _tetra()
    elif mode == "fusion-data":
        from tests.test_listen_fusion import _motion_iq

        iq = _motion_iq()
    elif mode == "aprs":
        iq = _aprs(b"!0100.00S/00200.00W-090/010/A=001000")
    elif mode == "dstar-data":
        iq = dstar_channel()
    elif mode in ("il2p", "fx25"):
        from tests.test_listen_channel import _aprs_burst

        iq = _aprs_burst(mode)
    else:
        from airsweeper.synth.dmr_data import packet
        from tests.test_listen_dmr import LRRP_FIX, _motorola

        head, rest = _motorola(17, LRRP_FIX)
        iq = packet(np.random.default_rng(8), 7, service=(None, rest, False), extended=head)
    # Seed a completed window under the older stamp, without changing the reader under test.
    prior_version = "2" if mode == "fusion-data" else ("old" if prior is None else str(prior))
    with monkeypatch.context() as old:
        old.setattr(listen, "_reader_revision", lambda _: prior, raising=False)
        path = _cli_database(tmp_path, iq, mode)
    with closing(sqlite3.connect(path)) as db, db:
        (previous,) = db.execute("SELECT key FROM progress").fetchone()
        assert db.execute("SELECT count(*) FROM positions").fetchone()[0]
        db.execute("DELETE FROM positions")
        db.execute("UPDATE messages SET version=?", (prior_version,))

    def calls_only():
        args = ["listen", "440", "--mode", mode, "--data", str(tmp_path), "--database", str(path)]
        assert cli.main([*args, "--out", str(path.parent)]) == 0

    if mode == "aprs":
        calls_only()  # A call-only run must neither refresh nor discard the old window.
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT key FROM progress").fetchall() == [(previous,)]
            assert db.execute(
                "SELECT count(*) FROM messages WHERE version=?", (prior_version,)
            ).fetchone() == (1,)
    _cli_database(tmp_path, None, mode)
    with closing(sqlite3.connect(path)) as db:
        (current,) = db.execute("SELECT key FROM progress").fetchone()
        assert current != previous, "completed window kept the old reader checkpoint"
        assert db.execute("SELECT count(*) FROM positions").fetchone()[0]
        assert set(db.execute("SELECT DISTINCT version FROM messages")) == {(version,)}
    # A calls-only APRS invocation must not wipe retained packet results.
    if mode == "aprs":
        calls_only()
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT key FROM progress").fetchall() == [(current,)]
            assert db.execute("SELECT count(*) FROM positions").fetchone()[0] == 1


@pytest.mark.parametrize(
    "mode,version",
    [
        ("mpt", "8"),
        ("p25-data", "8"),
        ("nxdn-data", "9"),
        ("dpmr-data", "4"),
        ("edacs", "3"),
        ("smartnet", "2"),
        ("m17-data", "4"),
    ],
)
def test_extended_reader_checkpoint_upgrade(tmp_path, monkeypatch, mode, version):
    monkeypatch.setenv("HOME", str(tmp_path))
    if mode == "mpt":
        from airsweeper.synth import trunking

        iq = trunking.make_mpt1327(np.random.default_rng(5), 1)
    elif mode == "p25-data":
        from airsweeper.synth import trunking

        iq = trunking.make_p25_control(np.random.default_rng(4), 1)
    elif mode == "nxdn-data":
        from airsweeper.synth import narrow_voice

        iq = narrow_voice.cac([bytes.fromhex("180001020000000000000084000000000000")], 2400)
    elif mode == "dpmr-data":
        from tests.test_listen_clear_signalling import _dpmr_boundaries_iq

        iq = _dpmr_boundaries_iq()
    elif mode == "edacs":
        from airsweeper.synth import trunking

        iq = trunking.make_edacs(np.random.default_rng(4), 1)
    elif mode == "smartnet":
        from airsweeper.synth import trunking

        iq = resample_poly(trunking.make_smartnet(np.random.default_rng(4), 1), 4, 3)
    else:
        from airsweeper.synth.m17 import packet

        iq = packet("checkpoint")
    with monkeypatch.context() as old:
        old.setattr(listen, "_reader_revision", lambda _: None, raising=False)
        path = _cli_database(tmp_path, iq, mode)
    with closing(sqlite3.connect(path)) as db, db:
        (previous,) = db.execute("SELECT key FROM progress").fetchone()
        assert db.execute("SELECT count(*) FROM messages WHERE passed=1").fetchone()[0]
        db.execute("UPDATE messages SET version='old'")
    _cli_database(tmp_path, None, mode)
    with closing(sqlite3.connect(path)) as db:
        (current,) = db.execute("SELECT key FROM progress").fetchone()
        assert current != previous, "completed window kept the old reader checkpoint"
        assert {str(row[0]) for row in db.execute("SELECT DISTINCT version FROM messages")} == {
            version
        }


def test_changed_reader_checkpoint_revisions():
    from airsweeper import listen_dmr, listen_mpt, listen_packet, listen_packet_fec
    from airsweeper.listen import dpmr, edacs, fusion, m17, nxdn, p25, smartnet
    from airsweeper.listen import dstar as dstar_reader

    assert listen._reader_revision("p25-data") == p25.VERSION == 8
    assert listen._reader_revision("p25-1") == 1
    assert listen._reader_revision("nxdn-data") == nxdn.VERSION == 9
    assert listen._reader_revision("dpmr-data") == dpmr.VERSION == 4
    assert listen._reader_revision("edacs") == edacs.VERSION == 3
    assert listen._reader_revision("smartnet") == smartnet.VERSION == 2
    assert listen._reader_revision("m17-data") == m17.VERSION == 4
    assert listen._reader_revision("mpt") == listen_mpt.VERSION == 8
    assert listen._reader_revision("dmr-data") == listen_dmr.VERSION == 17
    assert listen._reader_revision("fusion-data") == fusion.VERSION == 4
    assert listen._reader_revision("dstar-data") == dstar_reader.VERSION == 5
    assert listen._reader_revision("aprs") == listen_packet.VERSION == 8
    assert listen._reader_revision("il2p") == listen_packet_fec.VERSION == 5
    assert listen._reader_revision("fx25") == listen_packet_fec.VERSION == 5


@pytest.mark.parametrize(
    "mode,program,kind",
    [
        ("imet4", "imet4iq", "IMET"),
        ("imet54", "imet54mod", "IMET5"),
        ("lms6", "lms6Xmod", "LMS"),
        ("meisei", "meisei100mod", "MEISEI"),
    ],
)
def test_sonde_persistence(tmp_path, monkeypatch, mode, program, kind):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("AUTORX_DIR", str(tmp_path))
    report = {
        "type": kind,
        "id": "TEST",
        "frame": 8,
        "lat": 1,
        "lon": -2,
        "alt": 12,
        "vel_h": 5,
        "heading": 40,
        "sats": 8,
    }
    _program(
        tmp_path,
        program,
        f"sys.stdin.buffer.read()\nprint('sample_rate: 48000', file=sys.stderr)\nprint({json.dumps(report)!r})\n",
    )
    iq = np.zeros(48000, dtype="c8")
    with closing(sqlite3.connect(_cli_database(tmp_path, iq, mode))) as db:
        ((fmt, lat, lon, alt, speed, course),) = db.execute(
            "SELECT format,latitude,longitude,altitude,speed,course FROM positions"
        )
        assert fmt == mode and (lat, lon, alt, speed, course) == (1, -2, 12, 18, 40)


@pytest.mark.parametrize("mode", ["ax25", "dstar-data", "tetra-bsch"])
def test_fix_persistence(tmp_path, mode):
    if mode == "ax25":
        iq = np.concatenate(
            (
                _aprs(b"!0100.00S/00200.00W-090/010/A=001000"),
                _aprs(b"!0200.00S/00300.00W_123/004g005t010h80"),
            )
        )
        expected = {
            ("aprs", -1, -2, 304.8, 18.52, 90),
            ("aprs", -2, -3, None, None, None),  # Wind speed and modem baud are not motion.
        }
    elif mode == "dstar-data":
        body = b"GPRMC,124500,A,0100.00,S,00200.00,W,10.0,54.0,020101,,,A"
        iq = dstar_channel(sentence=b"$" + body + f"*{reduce(xor, body):02X}\r".encode())
        expected = {("dstar-nmea", -1, -2, None, 18.52, 54)}
    else:
        iq = _tetra()
        expected = {("tetra-lip", 180 / 2**24, -360 / 2**25, None, 12, 90)}
    with closing(sqlite3.connect(_cli_database(tmp_path, iq, mode))) as db:
        rows = db.execute("SELECT format,latitude,longitude,altitude,speed,course FROM positions")
        assert set(rows) == expected, f"missing stored {mode} fix or motion"


def test_replica_position(postgres_template, tmp_path):
    from tests.viewer.data import servers

    tetra = _cli_database(tmp_path / "tetra", _tetra(), "tetra-bsch")
    aprs = _cli_database(tmp_path / "aprs", _aprs(b"!0100.00S/00200.00W-090/010/A=001000"), "ax25")
    with servers.copy(postgres_template, "signalfix") as dsn, servers.connect(dsn) as pg:
        settings = tmp_path / "local"
        settings.write_text(dsn)
        settings.chmod(0o600)
        assert (
            cli.main(
                [
                    "listen",
                    "sync",
                    "--dsn-file",
                    str(settings),
                    "--database",
                    str(tetra),
                    "--database",
                    str(aprs),
                ]
            )
            == 0
        )
        rows = pg.execute("""SELECT format, ST_Y(geog::geometry), ST_X(geog::geometry),
                            altitude_m, speed_kmh, course_deg FROM radio.position""").fetchall()
        assert {row[0] for row in rows} == {"tetra-lip", "aprs"}
        for kind, lat, lon, alt, speed, course in rows:
            if kind == "tetra-lip":
                assert alt is None
                assert (lat, lon, speed, course) == (180 / 2**24, -360 / 2**25, 12, 90)
            else:
                assert (lat, lon, alt, speed, course) == pytest.approx((-1, -2, 304.8, 18.52, 90))

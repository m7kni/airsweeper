"""Exercise the offline flight readers with private, executable stand-ins only."""

import csv
import json
import sys

import numpy as np
import pytest

from airsweeper.listen_readers import ReaderError
from airsweeper.synth import acars, modes

PROGRAMS = {
    "dumpvdl2": (105000, 136975000, "--version", "dumpvdl2 2.7.0 (libacars 2)"),
    "dumphfdl": (12000, 10081000, "--version", "dumphfdl 1.7.0 (libacars 2)"),
    "acarsdec": (
        48000,
        131550000,
        "-m 4 --sndfile file=/dev/stdin,subtype=2,endian=little --output json:file:path=- -V",
        "Acarsdec v4.7 Copyright",
    ),
    "readsb": (
        2400000,
        1090000000,
        "--help",
        "--ifile --iformat --device-type --raw --no-interactive --no-fix --no-fix-df",
    ),
}


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("UNRELATED", "private")

    def write(program, output="", *, code=0, banner=None, check=""):
        _, _, probe, version = PROGRAMS[program]
        tool = tmp_path / program
        tool.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
assert "UNRELATED" not in os.environ and os.getcwd() == os.environ["HOME"]
if args == {probe.split()!r}:
    print({version if banner is None else banner!r}, file=sys.stderr)
    sys.exit(0)
data = sys.stdin.buffer.read()
assert data
{check}
print({output!r})
print("private", file=sys.stderr)
sys.exit({code})
""")
        tool.chmod(0o700)

    return write


def samples():
    return acars.burst(None, address=" " * 7)


def events(program):
    from airsweeper.listen_air_cli import read

    rate, hz, *_ = PROGRAMS[program]
    return list(read(samples(), rate, program, hz=hz))


@pytest.mark.parametrize(
    ("program", "payload", "expected", "args", "size"),
    [
        (
            "dumpvdl2",
            {"vdl2": {"burst_len_octets": 99, "avlc": {}}},
            {"burst_len_octets": 99},
            "--iq-file - --sample-format S16_LE --oversample 1 --centerfreq 136975000 --output decoded:json:file:path=- 136975000",
            4,
        ),
        (
            "dumphfdl",
            {"hfdl": {"bit_rate": 1200, "lpdu": {}}},
            {"bit_rate": 1200},
            "--iq-file - --sample-format CS16 --sample-rate 12000 --centerfreq 10081.000 --output decoded:json:file:path=- 10081.000",
            4,
        ),
        (
            "acarsdec",
            {"error": 0, "level": -12.5, "mode": "2", "text": None, "tail": None},
            {"level_db": -12.5, "errors": 0},
            "-m 4 --sndfile file=/dev/stdin,subtype=2,endian=little --output json:file:path=-",
            2,
        ),
    ],
)
def test_offline_measurements(install, program, payload, expected, args, size):
    rate = PROGRAMS[program][0]
    data = samples()
    install(
        program,
        json.dumps(payload),
        check=f"assert args == {args.split()!r}\nassert len(data) == {len(data) * size} and any(data)",
    )
    [(delay, check, fields)] = events(program)
    assert delay == 0 and check is None
    assert fields == {"timing": "window", "time_window_s": len(data) / rate, **expected}


@pytest.mark.parametrize(
    ("program", "key", "rate_field", "value", "payload_field"),
    [
        ("dumpvdl2", "vdl2", "burst_len_octets", 99, "avlc"),
        ("dumphfdl", "hfdl", "bit_rate", 1200, "lpdu"),
    ],
)
def test_air_cli_public_signal_metadata(install, program, key, rate_field, value, payload_field):
    payload = {"src": {"id": "invented"}, "text": "not for storage", "lat": 0, "lon": 0}
    header = {rate_field: value, payload_field: payload}
    rows = [
        {key: {**header, "sig_level": -12.5, "noise_level": -26, "freq_skew": 0.5}},
        {key: {**header, "sig_level": True, "noise_level": float("inf"), "freq_skew": "unknown"}},
    ]
    install(program, "\n".join(json.dumps(row) for row in rows))
    first, damaged = events(program)
    common = {
        "timing": "window",
        "time_window_s": len(samples()) / PROGRAMS[program][0],
        rate_field: value,
    }
    assert first == (0, None, {**common, "sig_level": -12.5, "noise_level": -26, "freq_skew": 0.5})
    assert damaged == (0, None, common)


def test_readsb_checks_raw_frames_without_retaining_addresses(install):
    head = np.zeros(88, dtype=np.uint8)
    head[0] = head[4] = 1  # DF17, empty fields
    good = np.packbits(modes._frame(head, 0))
    bad = good.copy()
    bad[-1] ^= 1
    call = np.packbits(modes._acquisition(0))
    output = "\n".join(f"*{frame.tobytes().hex()};" for frame in (good, bad, call))
    install(
        "readsb",
        output,
        check="assert args == '--device-type ifile --ifile - --iformat SC16 --no-interactive --no-fix --no-fix-df --raw'.split()",
    )
    rows = events("readsb")
    assert [(check, data["df"]) for _, check, data in rows] == [("CRC-24", 17), ("CRC-24", 11)]
    assert all(set(data) == {"timing", "time_window_s", "df"} for _, _, data in rows)


@pytest.mark.parametrize("program", PROGRAMS)
def test_failures_are_not_silence(install, program, capsys):
    from airsweeper.listen_air_cli import status

    assert status(program) == "missing"
    with pytest.raises(ReaderError, match="missing"):
        events(program)
    install(program, banner="private")
    assert status(program) == "incompatible"
    with pytest.raises(ReaderError, match="incompatible"):
        events(program)
    install(program, "private", code=7)
    with pytest.raises(ReaderError, match="exit 7") as error:
        events(program)
    assert "private" not in str(error.value)
    install(program, '{"private": true}')
    with pytest.raises(ReaderError, match="invalid output") as error:
        events(program)
    assert "private" not in str(error.value)
    install(program)
    assert status(program) == "available"
    assert events(program) == []
    assert capsys.readouterr() == ("", "")


def test_window_offsets_follow_samples_not_tool_clocks(install):
    from airsweeper.listen_air_cli import read

    install("dumphfdl", json.dumps({"hfdl": {"bit_rate": 600, "t": {"sec": 1}}}))
    data = np.resize(samples(), 31 * 12000)
    rows = read(data, 12000, "dumphfdl", hz=10081000)
    assert [(delay, fields["time_window_s"]) for delay, _, fields in rows] == [(0, 30), (30, 1)]


@pytest.mark.parametrize("payload", ['{"level":NaN,"error":0}', '{"level":true,"error":false}'])
def test_non_numeric_measurements_are_errors(install, payload):
    install("acarsdec", payload)
    with pytest.raises(ReaderError, match="invalid output"):
        events("acarsdec")


def test_only_explicit_offline_channels(install):
    from airsweeper.listen_air_cli import OFFLINE_AVIATION, read
    from airsweeper.listen_readers import PACKET_READERS

    assert not set(PROGRAMS).intersection(PACKET_READERS)
    expected = {name: ("air_cli", spec[0]) for name, spec in PROGRAMS.items()}
    assert expected == OFFLINE_AVIATION
    for mode, rate, hz in [("other", 48000, 1), ("acarsdec", 12000, 1), ("acarsdec", 48000, 0)]:
        with pytest.raises(ValueError, match="tuned"):
            list(read(samples(), rate, mode, hz=hz))


def test_crash_discounts_even_valid_output(install):
    install(
        "acarsdec", check='print(\'{"error":0,"level":-10}\', flush=True)\nos.kill(os.getpid(), 9)'
    )
    with pytest.raises(ReaderError, match="exit -"):
        events("acarsdec")


def test_detector_probe_without_providers(tmp_path, monkeypatch, install):
    import os
    import subprocess

    for key in tuple(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key)
    install("acarsdec")
    code = """import sys
from airsweeper.cli import main
assert main(["detectors", "--data", sys.argv[1]]) == 0
assert "airsweeper.telemetry" not in sys.modules
assert not any(name.startswith("opentelemetry") for name in sys.modules)
"""
    probe = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        timeout=30,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "acarsdec: available" in probe.stdout


def test_acars_levels_across_windows(tmp_path, monkeypatch, install):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    monkeypatch.setenv("HOME", str(tmp_path))
    install(
        "acarsdec",
        check="""
import array, json, math
pcm = array.array('h', data)
if sys.byteorder != 'little':
    pcm.byteswap()
peak = max(map(abs, pcm))
if peak:
    print(json.dumps({'error': 0, 'level': 20 * math.log10(peak / 32767)}))
""",
    )
    # Identical AM bursts at different gains, followed by a silent final window.
    rate = 48000
    iq = np.zeros(61 * rate, dtype=np.complex64)
    burst = samples() * 0.4
    for start, gain in [(rate, 1), (31 * rate, 0.1)]:
        iq[start : start + len(burst)] = gain * burst
    write_scene(tmp_path / "recordings", "invented-levels", iq, 131550000, rate)
    out = tmp_path / "private"
    db = out / "listen.db"
    args = [
        "listen",
        "131.55",
        "--mode",
        "acarsdec",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
        "--save-data",
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(db)) as connection:
        strong, weak = [
            json.loads(fields)["decoded"]["level_db"]
            for (fields,) in connection.execute(
                "SELECT fields FROM observations WHERE protocol='acarsdec' ORDER BY sample_offset"
            )
        ]
    assert strong - weak == pytest.approx(20, abs=0.05)


def test_offline_cli_store(tmp_path, monkeypatch, install, capsys):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert cli.main(["detectors"]) == 0
    assert "acarsdec: missing" in capsys.readouterr().out
    out = tmp_path / "private"
    db = out / "listen.db"
    args = [
        "listen",
        "131.55",
        "--mode",
        "acarsdec",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1
    assert "needs --save-data" in capsys.readouterr().err
    args.append("--save-data")
    assert cli.main(args) == 1
    assert "acarsdec missing" in capsys.readouterr().err
    write_scene(tmp_path / "recordings", "invented-air", samples(), 131550000, 48000)
    output = json.dumps({"error": 0, "level": -10, "text": None})
    install("acarsdec", output, code=7)
    assert cli.main(args) == 1
    assert "failed stretches" in capsys.readouterr().err
    install("acarsdec", output)
    assert cli.main(args) == 0
    with closing(sqlite3.connect(db)) as connection:
        [(protocol, hz, fields)] = connection.execute(
            "SELECT protocol,frequency_hz,fields FROM observations"
        )
        assert not connection.execute("SELECT 1 FROM messages").fetchall()
    assert (protocol, hz) == ("acarsdec", 131550000)
    data = json.loads(fields)["decoded"]
    assert data["level_db"] == -10 and "text" not in data


def _hfdl_payload(*, bit_rate=1200, lpdu=None):
    return {
        "hfdl": {
            "bit_rate": bit_rate,
            "sig_level": -12.5,
            "noise_level": -26.0,
            "freq_skew": 0.5,
            "lpdu": lpdu,
        }
    }


def _hfdl_lpdu(hfnpdu, *, direction="downlink", acars=None):
    aircraft = {
        "type": "Aircraft",
        "id": 7,
        "ac_info": {"icao": "00012D"},
    }
    ground = {"type": "Ground station", "id": 4, "name": "INVENTED"}
    src, dst = (aircraft, ground) if direction == "downlink" else (ground, aircraft)
    lpdu = {
        "err": False,
        "src": src,
        "dst": dst,
        "type": {"id": 13, "name": "Unnumbered data"},
        "hfnpdu": hfnpdu,
    }
    return lpdu


def _hfdl_acars(hfnpdu, acars):
    hfnpdu = dict(hfnpdu)
    hfnpdu["acars"] = acars
    return hfnpdu


def _nested(value, depth):
    for index in range(depth):
        value = {f"level_{index}": value}
    return value


def _cpdlc_route_clearance(extra_depth=0):
    rte_info = {"route": "TEST ROUTE", "level": 350, "fixes": ["EXA", "EXB"]}
    if extra_depth:
        rte_info["extra"] = _nested("END", extra_depth)
    return {
        "msg_type": "fans1a_cpdlc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "cpdlc": {
            "err": False,
            "header": {"msg_id": 2},
            "atc_uplink_msg": {
                "atc_uplink_msg_element_id": {
                    "data": {
                        "rte_clearance": {
                            "rte_info_seq": [{"rte_info": rte_info}],
                        }
                    }
                }
            },
        },
    }


def test_dumphfdl_retains_payloads_positions_parties_and_text(install):
    performance = {
        "err": False,
        "type": {"id": 0xD1, "name": "Performance data"},
        "version": 1,
        "flight_id": "ZZ0001",
        "pos": {"lat": -0.5, "lon": 0.25},
        "time": {"hour": 1, "min": 2, "sec": 3},
    }
    text = "TEST.ADS.TEST01"
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]},
    }
    acars = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reassembly": "complete",
        "reg": "TEST1A",
        "mode": "2",
        "label": "B6",
        "blk_id": "1",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_num": "M01A",
        "msg_num_seq": "A",
        "msg_text": text,
        "arinc622": envelope,
    }
    enveloped = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, acars)
    rows = [
        _hfdl_payload(lpdu=_hfdl_lpdu(performance)),
        _hfdl_payload(lpdu=_hfdl_lpdu(enveloped)),
    ]
    install("dumphfdl", "\n".join(json.dumps(row) for row in rows))
    first, second = events("dumphfdl")
    assert first[0] == second[0] == 0
    assert first[1] == second[1] == "HFDL LPDU FCS"
    common = {"bit_rate": 1200, "sig_level": -12.5, "noise_level": -26.0, "freq_skew": 0.5}
    assert first[2]["parties"] == [
        {"role": "sender", "scheme": "icao24", "value": "00012D"},
        {"role": "receiver", "scheme": "hfdl-gs", "value": "4"},
    ]
    assert first[2]["lpdu_type"] == "Unnumbered data" and first[2]["direction"] == "downlink"
    assert first[2]["flight_id"] == "ZZ0001"
    assert first[2]["latitude"] == -0.5 and first[2]["longitude"] == 0.25
    assert first[2]["position_format"] == "hfdl"
    assert first[2]["hfnpdu"] == performance
    assert common.items() <= first[2].items()
    assert second[2]["text"] == text
    assert second[2]["registration"] == "TEST1A" and second[2]["label"] == "B6"
    assert second[2]["flight_id"] == "ZZ0001" and second[2]["block_id"] == "1"
    assert second[2]["application"] == "adsc"
    assert second[2]["arinc622"] == envelope
    assert second[2]["latitude"] == -0.5 and second[2]["longitude"] == 0.25
    assert second[2]["altitude_m"] == pytest.approx(121.92)
    assert {"role": "sender", "scheme": "registration", "value": "TEST1A"} in second[2]["parties"]
    assert {"role": "sender", "scheme": "flight", "value": "ZZ0001"} in second[2]["parties"]
    assert common.items() <= second[2].items()


def test_dumphfdl_cpdlc_bad_crc_and_lpdu_error(install):
    envelope = {
        "msg_type": "fans1a_cpdlc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "cpdlc": {"err": False, "header": {"msg_id": 2}, "msg_elements": [{"dM0": None}]},
    }
    good = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reg": "TEST1A",
        "mode": "2",
        "label": "BA",
        "blk_id": "2",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_text": "TEST.AT1.TEST01",
        "arinc622": envelope,
    }
    bad_crc = dict(good, crc_ok=False)
    cpdlc = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, good)
    bad = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, bad_crc)
    failed = {"err": True}
    rows = [
        _hfdl_payload(lpdu=_hfdl_lpdu(cpdlc)),
        _hfdl_payload(lpdu=_hfdl_lpdu(bad)),
        _hfdl_payload(lpdu=failed),
    ]
    install("dumphfdl", "\n".join(json.dumps(row) for row in rows))
    first, second, third = events("dumphfdl")
    assert first[1] == "HFDL LPDU FCS"
    assert first[2]["application"] == "cpdlc" and first[2]["arinc622"] == envelope
    assert first[2]["text"] == "TEST.AT1.TEST01"
    assert second[1] == "HFDL LPDU FCS"
    assert "text" not in second[2] and "application" not in second[2]
    assert "arinc622" not in second[2] and second[2]["lpdu_type"] == "Unnumbered data"
    assert third[1] is None
    assert set(third[2]) == {
        "timing",
        "time_window_s",
        "bit_rate",
        "sig_level",
        "noise_level",
        "freq_skew",
    }


def test_dumphfdl_retains_deep_cpdlc_route_clearance(install):
    envelope = _cpdlc_route_clearance(extra_depth=4)
    acars = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reg": "TEST1A",
        "mode": "2",
        "label": "BA",
        "blk_id": "2",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_text": "TEST.AT1.TEST01",
        "arinc622": envelope,
    }
    cpdlc = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, acars)
    following = {
        "err": False,
        "type": {"id": 0xD1, "name": "Performance data"},
        "version": 1,
        "flight_id": "ZZ0002",
    }
    rows = [
        _hfdl_payload(lpdu=_hfdl_lpdu(cpdlc)),
        _hfdl_payload(lpdu=_hfdl_lpdu(following)),
    ]
    install("dumphfdl", "\n".join(json.dumps(row) for row in rows))
    first, second = events("dumphfdl")
    assert first[1] == second[1] == "HFDL LPDU FCS"
    assert first[2]["application"] == "cpdlc"
    assert first[2]["arinc622"] == envelope
    assert first[2]["text"] == "TEST.AT1.TEST01"
    assert first[2]["registration"] == "TEST1A"
    assert second[2]["lpdu_type"] == "Unnumbered data"
    assert second[2]["flight_id"] == "ZZ0002"
    assert second[2]["hfnpdu"]["type"]["name"] == "Performance data"


def test_dumphfdl_skips_over_limit_record_and_keeps_reading(install):
    envelope = _cpdlc_route_clearance(extra_depth=70)
    acars = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reg": "TEST1A",
        "mode": "2",
        "label": "BA",
        "blk_id": "2",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_text": "TEST.AT1.TEST01",
        "arinc622": envelope,
    }
    oversized = _hfdl_payload(
        lpdu=_hfdl_lpdu(
            _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, acars)
        )
    )
    following = {
        "err": False,
        "type": {"id": 0xD1, "name": "Performance data"},
        "version": 1,
        "flight_id": "ZZ0002",
    }
    rows = [oversized, _hfdl_payload(lpdu=_hfdl_lpdu(following))]
    install("dumphfdl", "\n".join(json.dumps(row) for row in rows))
    (row,) = events("dumphfdl")
    assert row[1] == "HFDL LPDU FCS"
    assert row[2]["lpdu_type"] == "Unnumbered data"
    assert row[2]["flight_id"] == "ZZ0002"
    assert row[2]["hfnpdu"]["type"]["name"] == "Performance data"


def test_dumphfdl_persists_clear_ohma_text(tmp_path, monkeypatch, install):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    text = "OHMA WEATHER TEST 010000Z"
    ohma = {"err": 0, "version": "1", "text": text}
    acars = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reg": "TEST1A",
        "mode": "2",
        "label": "H1",
        "blk_id": "1",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_text": "OHMAVEVTVA==",
        "ohma": ohma,
    }
    enveloped = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, acars)
    install("dumphfdl", json.dumps(_hfdl_payload(lpdu=_hfdl_lpdu(enveloped))))
    write_scene(tmp_path / "recordings", "invented", samples(), 10_081_000, 12000)
    out = tmp_path / "private"
    db = out / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "10.081",
                "--mode",
                "dumphfdl",
                "--data",
                str(tmp_path),
                "--out",
                str(out),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as connection:
        [(stored_text, fields)] = connection.execute("SELECT text,fields FROM messages").fetchall()
    decoded = json.loads(fields)["decoded"]
    assert decoded["application"] == "ohma"
    assert decoded["ohma"] == ohma
    assert decoded["text"] == text
    assert stored_text == text
    report = tmp_path / "ohma.csv"
    assert (
        cli.main(
            [
                "listen",
                "query",
                "--database",
                str(db),
                "--text",
                "WEATHER TEST",
                "--format",
                "csv",
                "--output",
                str(report),
            ]
        )
        == 0
    )
    with report.open() as handle:
        assert [row["text"] for row in csv.DictReader(handle)] == [text]


def test_dumphfdl_persists_clear_miam_body_and_text(tmp_path, monkeypatch, install):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    text = "MIAM WEATHER TEST 010000Z"
    parsed = {
        "version": 2,
        "pdu_type": 0,
        "data": {
            "msg_num": 3,
            "ack_required": False,
            "acars": {
                "label": "ZZ",
                "message": {"text": text},
            },
        },
    }
    acars = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reg": "TEST1A",
        "mode": "2",
        "label": "MA",
        "blk_id": "1",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_text": "T00!!!!!|!!!!!",
        "miam": {"single_transfer": {"miam_core": parsed}},
    }
    enveloped = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, acars)
    install("dumphfdl", json.dumps(_hfdl_payload(lpdu=_hfdl_lpdu(enveloped))))
    write_scene(tmp_path / "recordings", "invented", samples(), 10_081_000, 12000)
    out = tmp_path / "private"
    db = out / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "10.081",
                "--mode",
                "dumphfdl",
                "--data",
                str(tmp_path),
                "--out",
                str(out),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as connection:
        [(stored_text, fields)] = connection.execute("SELECT text,fields FROM messages").fetchall()
    decoded = json.loads(fields)["decoded"]
    assert decoded["application"] == "miam"
    assert decoded["miam"]["single_transfer"]["miam_core"] == parsed
    assert decoded["text"] == text
    assert stored_text == text
    report = tmp_path / "miam.csv"
    assert (
        cli.main(
            [
                "listen",
                "query",
                "--database",
                str(db),
                "--text",
                "WEATHER TEST",
                "--format",
                "csv",
                "--output",
                str(report),
            ]
        )
        == 0
    )
    with report.open() as handle:
        assert [row["text"] for row in csv.DictReader(handle)] == [text]


def test_dumphfdl_persists_positions_parties_and_text(tmp_path, monkeypatch, install):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    text = "TEST.ADS.TEST01"
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]},
    }
    acars = {
        "err": False,
        "crc_ok": True,
        "more": False,
        "reg": "TEST1A",
        "mode": "2",
        "label": "B6",
        "blk_id": "1",
        "ack": "!",
        "flight": "ZZ0001",
        "msg_text": text,
        "arinc622": envelope,
    }
    performance = {
        "err": False,
        "type": {"id": 0xD1, "name": "Performance data"},
        "version": 1,
        "flight_id": "ZZ0001",
        "pos": {"lat": -0.5, "lon": 0.25},
        "time": {"hour": 1, "min": 2, "sec": 3},
    }
    enveloped = _hfdl_acars({"err": False, "type": {"id": 0xFF, "name": "Enveloped data"}}, acars)
    output = "\n".join(
        json.dumps(row)
        for row in (
            _hfdl_payload(lpdu=_hfdl_lpdu(performance)),
            _hfdl_payload(lpdu=_hfdl_lpdu(enveloped)),
        )
    )
    install("dumphfdl", output)
    write_scene(tmp_path / "recordings", "invented", samples(), 10_081_000, 12000)
    out = tmp_path / "private"
    db = out / "listen.db"
    args = [
        "listen",
        "10.081",
        "--mode",
        "dumphfdl",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
        "--save-data",
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(db)) as connection:
        messages = connection.execute(
            "SELECT protocol,text,fields FROM messages ORDER BY id"
        ).fetchall()
        positions = connection.execute(
            "SELECT format,latitude,longitude,altitude FROM positions ORDER BY message"
        ).fetchall()
    assert len(messages) == 2
    assert all(protocol == "dumphfdl" for protocol, _, _ in messages)
    assert any(stored_text == text for _, stored_text, _ in messages)
    stored = [json.loads(fields)["decoded"] for _, _, fields in messages]
    assert any(row.get("text") == text for row in stored)
    assert any(row["flight_id"] == "ZZ0001" for row in stored)
    assert all(
        {"role": "sender", "scheme": "icao24", "value": "00012D"} in row["parties"]
        for row in stored
    )
    assert positions == [
        ("hfdl", -0.5, 0.25, None),
        ("hfdl", -0.5, 0.25, pytest.approx(121.92)),
    ] or positions == [
        ("hfdl", -0.5, 0.25, pytest.approx(121.92)),
        ("hfdl", -0.5, 0.25, None),
    ]

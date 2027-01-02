"""Harvest clear calling data and route model-specific sensor readers using invented IQ."""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.catalogue import Catalogue
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.examine import Examiner
from airsweeper.harvest import amateur, events
from airsweeper.harvest.calls import Calls
from airsweeper.harvest.decode import reader_context
from airsweeper.harvest.stream import Tuning
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Reader
from airsweeper.storage import Folder
from airsweeper.synth import calling, pulses, srd, tones
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene
from tests.calling_frames import fleet_extended, fleet_gps, mdc_call

CALL_HZ = 440_000_000
RATE = 48_000
MDC_TAIL = bytes.fromhex("8015002a")


def _harvest(output, source, *channels, retain=True):
    args = ["harvest", "--data", str(output), "--jobs", "1", str(source)]
    if retain:
        args.append("--retain")
    for channel in channels:
        args.extend(["--channel", channel])
    assert cli.main(args) == 0


def _messages(folder):
    with closing(sqlite3.connect(folder / "harvest.db")) as db:
        return [
            (mode, ok, check, json.loads(fields), raw)
            for mode, ok, check, fields, raw in db.execute(
                "SELECT protocol,passed,check_kind,fields,raw FROM messages ORDER BY utc"
            )
        ]


def test_retained_fm_calling(tmp_path):
    # The checked FleetSync burst starts before the minute boundary and ends
    # after it. The other checked frames are identical but sent twice.
    iq = np.zeros(61 * RATE, np.complex64)
    for at, word in (
        (1.0, calling.mdc(21)),
        (2.0, calling.mdc(21, damage=True)),
        (3.0, calling.mdc(21)),
        (59.9, calling.fleet(1020)),
        (60.4, calling.fleet(1020, damage=True)),
    ):
        wave = calling.burst(word)
        first = round(at * RATE)
        iq[first : first + len(wave)] = wave
    capture = tmp_path / "calling"
    capture.mkdir()
    write_scene(capture, "calls", iq, CALL_HZ, RATE)
    source = capture / "calls.sigmf-meta"
    kept = tmp_path / "kept"
    _harvest(kept, source, f"{CALL_HZ}:15000:listen-nfm")
    rows = _messages(kept)
    assert [r[0] for r in rows] == ["mdc1200", "mdc1200", "fleetsync"], (
        "harvest did not keep exactly the three checked calling bursts"
    )
    start = datetime.fromisoformat(json.loads(source.read_text())["captures"][0]["core:datetime"])
    for (mode, ok, check, fields, raw), at, expected in zip(
        rows,
        (1.0, 3.0, 59.9),
        (
            {("sender", "21")},
            {("sender", "21")},
            {("sender", "102/1020"), ("receiver", "102/1022")},
        ),
        strict=True,
    ):
        assert ok == 1 and check
        assert raw == bytes.fromhex(fields["decoded"]["frame_hex"])
        assert {
            (p["role"], p["value"]) for p in fields["parties"] if p["scheme"] == mode
        } == expected
        assert fields["sample_offset"] / RATE == pytest.approx(at + 64 / 1200, abs=0.003)
        delay = (datetime.fromisoformat(fields["utc"]) - start).total_seconds()
        assert delay == pytest.approx(fields["sample_offset"] / RATE, abs=1e-6)

    default = tmp_path / "default"
    _harvest(default, source, f"{CALL_HZ}:15000:calling", retain=False)
    assert not _messages(default)
    assert not list(default.glob("audio/*"))


def test_double_mdc_cli_retained(tmp_path):
    iq = np.zeros(61 * RATE, np.complex64)
    for at, opcode, damaged in ((1.0, 0x35, False), (2.0, 0x55, True), (59.80, 0x55, False)):
        wave = calling.burst(calling.mdc_double(opcode, 31, MDC_TAIL, damage_second=damaged))
        first = round(at * RATE)
        iq[first : first + len(wave)] = wave
    meta = write_scene(tmp_path, "double", iq, CALL_HZ, RATE)
    kept = tmp_path / "kept"
    _harvest(kept, tmp_path / "double.sigmf-meta", f"{CALL_HZ}:15000:listen-fm-signalling")

    # The 0x55 second block crosses 60 s. Keep one checked event at its
    # original onset, not a duplicate or a row for the earlier damaged copy.
    rows = _messages(kept)
    assert [fields["decoded"]["opcode"] for _, _, _, fields, _ in rows] == [0x35, 0x55], (
        "retained harvest lost, split or repeated a checked double MDC burst"
    )
    for (mode, ok, check, fields, raw), start in zip(rows, (1.0, 59.80), strict=True):
        assert (mode, ok, check) == ("mdc1200", 1, "CRC16 and convolutional parity")
        decoded = fields["decoded"]
        assert (decoded["argument"], decoded["unit"], decoded["frame_bits"]) == (0x80, 31, 112)
        assert "parties" not in fields and "parties" not in decoded
        assert raw == bytes.fromhex(decoded["frame_hex"])
        at = fields["sample_offset"] / RATE
        assert at == pytest.approx(start + 64 / 1200, abs=0.003)
        assert (
            datetime.fromisoformat(fields["utc"]) - datetime.fromisoformat(meta.start)
        ).total_seconds() == pytest.approx(at, abs=1e-6)
    with closing(sqlite3.connect(kept / "harvest.db")) as db:
        assert not db.execute("SELECT 1 FROM calls").fetchone()
        assert not db.execute("SELECT 1 FROM positions").fetchone()
    assert not list(kept.glob("audio/*"))


def test_double_mdc_roles_and_extended_fleetsync_cli_retained(tmp_path):
    iq = np.zeros(62 * RATE, np.complex64)
    text = b"TEST MSG 1 ABCD " * 8
    bursts = (
        (1.0, mdc_call(0x35, 42, bytes.fromhex("830d0033"), argument=0x89)),
        (5.0, fleet_extended(1020, flags1=0x43, text=b"BAD BLOCK", damage_index=2)),
        # Only the preceding minute owns the onset, but the frame ends after 61 s.
        (59.9, fleet_extended(1020, flags1=0x43, text=text)),
    )
    for at, word in bursts:
        wave = calling.burst(word)
        first = round(at * RATE)
        iq[first : first + len(wave)] = wave
    write_scene(tmp_path, "extended", iq, CALL_HZ, RATE)
    kept = tmp_path / "kept"
    source = tmp_path / "extended.sigmf-meta"
    _harvest(kept, source, f"{CALL_HZ}:15000:listen-fm-signalling")
    rows = _messages(kept)
    assert [r[0] for r in rows] == ["mdc1200", "fleetsync"]
    assert all(ok == 1 and check for _, ok, check, _, _ in rows)
    assert all(
        raw == bytes.fromhex(fields["decoded"]["frame_hex"]) for _, _, _, fields, raw in rows
    )
    mdc_fields = rows[0][3]
    assert mdc_fields["decoded"]["command"] == "call alert"
    assert {(p["role"], p["value"]) for p in mdc_fields["parties"]} == {
        ("sender", "51"),
        ("receiver", "42"),
    }
    fleet_fields = rows[1][3]
    assert fleet_fields["decoded"]["text"] == text.decode()
    assert fleet_fields["decoded"]["destination_fleet"] == 105
    assert {(p["role"], p["value"]) for p in fleet_fields["parties"]} == {
        ("sender", "102/1020"),
        ("receiver", "105/1022"),
    }
    assert not list(kept.glob("audio/*"))

    # A separate, contiguous expected-signal cut checks the public count and no content.
    wave = calling.burst(fleet_extended(1020, flags1=0x43, text=text))
    write_scene(tmp_path, "fleet", np.pad(wave, RATE // 5), CALL_HZ, RATE)
    summary = tmp_path / "summary"
    _harvest(summary, tmp_path / "fleet.sigmf-meta", f"{CALL_HZ}:15000:calling", retain=False)
    with closing(sqlite3.connect(summary / "harvest.db")) as db:
        assert db.execute("SELECT protocol,certainty,frames FROM harvest").fetchall() == [
            ("fleetsync", "decoded", 1)
        ]
        assert not db.execute("SELECT 1 FROM messages").fetchone()
        assert not db.execute("SELECT 1 FROM positions").fetchone()
    assert not list(summary.glob("audio/*"))


def test_retained_fleetsync_gps_position(tmp_path):
    latitude = 51 + 30.5 / 60
    longitude = -(2 + 15.25 / 60)
    iq = np.zeros(4 * RATE, np.complex64)
    wave = calling.burst(fleet_gps(1020, latitude=latitude, longitude=longitude))
    first = round(1.0 * RATE)
    iq[first : first + len(wave)] = wave
    write_scene(tmp_path, "gps", iq, CALL_HZ, RATE)
    kept = tmp_path / "kept"
    _harvest(kept, tmp_path / "gps.sigmf-meta", f"{CALL_HZ}:15000:listen-fm-signalling")
    rows = _messages(kept)
    assert [row[0] for row in rows] == ["fleetsync"]
    _, ok, check, fields, raw = rows[0]
    assert ok == 1 and check
    decoded = fields["decoded"]
    assert decoded["position_format"] == "fleetsync-gps"
    assert raw == bytes.fromhex(decoded["frame_hex"])
    assert {(p["role"], p["value"]) for p in fields["parties"]} == {
        ("sender", "102/1020"),
        ("receiver", "102/1022"),
    }
    with closing(sqlite3.connect(kept / "harvest.db")) as db:
        positions = db.execute("SELECT latitude,longitude,format FROM positions").fetchall()
    assert len(positions) == 1
    assert positions[0][0] == pytest.approx(latitude, abs=1e-5)
    assert positions[0][1] == pytest.approx(longitude, abs=1e-5)
    assert positions[0][2] == "fleetsync-gps"


def test_mixed_nfm_keeps_long_fleetsync_across_minute(tmp_path, capsys):
    text = b"TEST MSG 1 ABCD " * 8
    iq = np.zeros(64 * RATE, np.complex64)
    for at, damaged in ((59.9, False), (61.5, True)):
        word = fleet_extended(1020, flags1=0x43, text=text)
        if damaged:
            word[-8] ^= 1  # Flip a CRC bit before the edge of the final block.
        wave = calling.burst(word)
        first = round(at * RATE)
        iq[first : first + len(wave)] = wave
    write_scene(tmp_path, "mixed", iq, CALL_HZ, RATE)
    source = tmp_path / "mixed.sigmf-meta"
    channel = f"{CALL_HZ}:15000:listen-nfm"

    kept = tmp_path / "kept"
    _harvest(kept, source, channel)
    rows = _messages(kept)
    assert [row[0] for row in rows] == ["fleetsync"], (
        "mixed NFM must retain the complete crossing frame exactly once"
    )
    [(_, passed, check, fields, raw)] = rows
    assert (passed, check) == (1, "CRC15 and even parity")
    assert raw == bytes.fromhex(fields["decoded"]["frame_hex"])
    assert fields["decoded"]["text"] == text.decode()
    at = fields["sample_offset"]
    assert at / RATE == pytest.approx(59.9 + 64 / 1200, abs=0.003)
    assert fields["window_first"] <= at < fields["window_first"] + fields["window_samples"]
    assert fields["window_first"] + fields["window_samples"] == 60 * RATE

    summary = tmp_path / "summary"
    args = ["harvest", "--data", str(summary), str(source), "--channel", channel]
    assert cli.main(args) == 2
    assert "private channel output requires --retain" in capsys.readouterr().err
    assert not (summary / "harvest.db").exists()
    assert not list(summary.glob("audio/*"))


@pytest.mark.parametrize(
    ("opcode", "first_block"), [(0x35, "3580001fc03900"), (0x55, "5580001f24a000")]
)
def test_double_mdc_cli_summary_and_listen(tmp_path, opcode, first_block):
    captures = tmp_path / "recordings"
    captures.mkdir()
    for name, damaged, start in (
        ("checked", False, "2000-01-01T00:00:00Z"),
        ("damaged", True, "2000-01-01T00:00:02Z"),
    ):
        wave = calling.burst(calling.mdc_double(opcode, 31, MDC_TAIL, damage_second=damaged))
        write_scene(captures, name, np.pad(wave, RATE // 5), CALL_HZ, RATE, start=start)

    summary = tmp_path / "summary"
    _harvest(summary, captures, f"{CALL_HZ}:15000:calling", retain=False)
    with closing(sqlite3.connect(summary / "harvest.db")) as db:
        rows = db.execute(
            "SELECT visits>0,protocol,certainty,frames FROM harvest ORDER BY path"
        ).fetchall()
        assert rows == [(1, "mdc1200", "decoded", 1), (1, "", "unknown", 0)], (
            "summary harvest must count only the complete checked double MDC burst"
        )
        assert not db.execute("SELECT 1 FROM messages").fetchone()
        assert not db.execute("SELECT 1 FROM calls").fetchone()
        assert not db.execute("SELECT 1 FROM intervals").fetchone()
    assert not list(summary.glob("audio/*"))

    # Unlike harvest, explicit listen data retention allows both checked blocks.
    out = tmp_path / "listen"
    db_path = out / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "nfm",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db_path),
        "--save-data",
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(db_path)) as db:
        [(mode, ok, raw)] = db.execute("SELECT protocol,passed,raw FROM messages")
    assert (mode, ok, raw) == ("mdc1200", 1, bytes.fromhex(first_block + "8015002ae1e000"))


@pytest.mark.parametrize("mode", ["dtmf", "zvei", "ccir", "eea"])
def test_tones_stay_measured(tmp_path, mode):
    if mode == "dtmf":
        audio = tones._dial(np.random.default_rng(19), "7351940")
        short = tones._dial(np.random.default_rng(19), "73")
    else:
        table, length = {
            "zvei": (tones.ZVEI, 0.07),
            "ccir": (tones.CCIR, 0.1),
            "eea": (tones.EEA, 0.04),
        }[mode]
        audio = tones._five_tone("73519", table, length)
        short = tones._five_tone("7351", table, length)
    # With a wide high-rate input the bank reads four-second cores. Use a
    # tone sequence on both sides of the first seam as well as a short control.
    rate = 2 * RATE
    start = 3.92
    iq = fm(
        np.r_[
            np.zeros(round(start * rate)), np.repeat(audio, 2), np.zeros(rate), np.repeat(short, 2)
        ]
        * 2000,
        rate,
    )
    write_scene(tmp_path, "tones", iq, CALL_HZ, rate)
    kept = tmp_path / "kept"
    _harvest(kept, tmp_path / "tones.sigmf-meta", f"{CALL_HZ}:30000:listen-nfm")
    [(kind, ok, check, fields, raw)] = [row for row in _messages(kept) if row[0] == mode]
    assert kind == mode and ok is check is raw is None
    assert fields["certainty"] == "measured" and fields["partial_decode"]["reason"] == "no_check"
    assert fields["decoded"]["digits"] == ("7351940" if mode == "dtmf" else "73519")
    assert not {"parties", "measurements", "digits"} & fields.keys()
    assert fields["sample_offset"] / rate == pytest.approx(start, abs=0.025)


@pytest.mark.parametrize("reader", ["listen-nfm", "listen-fm-signalling"])
def test_dtmf_sequence_across_minute(tmp_path, reader):
    digits = "71529460285319604728"
    start = 59.5
    rng = np.random.default_rng(19)
    long = tones._dial(rng, digits)
    short = tones._dial(rng, "35")
    final = tones._dial(rng, "1953")
    audio = np.r_[np.zeros(round(start * RATE)), long, np.zeros(RATE), short, np.zeros(RATE), final]
    end_start = (len(audio) - len(final)) / RATE
    write_scene(tmp_path, "seam", fm(audio * 2000, RATE), CALL_HZ, RATE)
    source = tmp_path / "seam.sigmf-meta"
    kept = tmp_path / "kept"
    _harvest(kept, source, f"{CALL_HZ}:15000:{reader}")
    rows = [row for row in _messages(kept) if row[0] == "dtmf"]
    assert [fields["decoded"]["digits"] for _, _, _, fields, _ in rows] == [digits, "1953"], (
        "DTMF seam split or lost a sequence"
    )
    epoch = datetime.fromisoformat(json.loads(source.read_text())["captures"][0]["core:datetime"])
    for (_, ok, check, fields, raw), at in zip(rows, (start, end_start), strict=True):
        assert ok is check is raw is None
        assert (
            fields["certainty"] == "measured" and fields["partial_decode"]["reason"] == "no_check"
        )
        timestamp = datetime.fromisoformat(fields["utc"])
        assert fields["sample_offset"] / RATE == pytest.approx(at, abs=0.025)
        assert (timestamp - epoch).total_seconds() == pytest.approx(
            fields["sample_offset"] / RATE, abs=1e-6
        )

    if reader == "listen-fm-signalling":
        with closing(sqlite3.connect(kept / "harvest.db")) as db:
            assert not db.execute("SELECT 1 FROM calls").fetchone()
        assert not list(kept.glob("audio/*"))
        default = tmp_path / "default"
        _harvest(default, source, f"{CALL_HZ}:15000:dtmf", retain=False)
        assert not _messages(default)


def test_dtmf_does_not_join_missing_samples(tmp_path):
    # A missing saved cut must not be treated as a pause between digits, even
    # when the gap would be short enough to join had it actually been sampled.
    rng = np.random.default_rng(19)
    tune = Tuning(CALL_HZ, 15000)
    windows = []
    first = 0
    for digits in ("751", "296"):
        iq = fm(tones._dial(rng, digits) * 2000, RATE)
        stop = first + len(iq)
        times = (Span(first / RATE, stop / RATE),)
        candidate = Candidate(0, CALL_HZ - 7500, CALL_HZ + 7500, CALL_HZ, 10, 10, 1, times)
        windows.append((0, tune, Channel(candidate, RATE, iq, times, 0), stop))
        first = stop + RATE // 10
    meta = write_scene(tmp_path, "gap", np.zeros(stop, np.complex64), CALL_HZ, RATE)
    req = reader_context("listen-fm-signalling")
    history = amateur.FrameHistory(req.before, adjacent=req.adjacent)
    calls = Calls(meta, tmp_path)
    heard = []
    for (_, _, core, stop), extra in amateur.extended(windows, {tune: req.ahead}, {tune}):
        owner, merged = history.feed(core, extra)
        rows = events.call_window(
            calls,
            meta,
            core,
            merged,
            "fm-signalling",
            tmp_path,
            tmp_path / "gap.sigmf-meta",
            round(owner * RATE),
            stop,
        )
        heard.extend(row["decoded"]["digits"] for _, row in rows if row["mode"] == "dtmf")
    assert heard == ["751", "296"]


def test_calling_plan_does_not_add_audio(tmp_path, capsys):
    capture = tmp_path / "captures"
    capture.mkdir()
    rng = np.random.default_rng(21)
    iq = calling.GENERATORS[0].make(rng, 2)
    iq += (0.002 * (rng.standard_normal(len(iq)) + 1j * rng.standard_normal(len(iq)))).astype(
        np.complex64
    )
    write_scene(capture, "calls", iq, CALL_HZ, RATE)
    plan = ["cluster-plan", str(capture), "--reader", "listen-fm-signalling"]
    assert cli.main(plan) == 0
    [channel] = json.loads(capsys.readouterr().out)["channels"]
    assert channel.endswith(":listen-fm-signalling")
    out = tmp_path / "kept"
    _harvest(out, capture / "calls.sigmf-meta", channel)
    assert any(
        mode == "mdc1200" and ok == 1 and fields["decoded"]["unit"] == 23145
        for mode, ok, _, fields, _ in _messages(out)
    )
    with closing(sqlite3.connect(out / "harvest.db")) as db:
        assert not db.execute("SELECT 1 FROM calls").fetchone()
    assert not list(out.glob("audio/*"))


@pytest.mark.parametrize(
    ("model", "packet", "centre"),
    [("EnOcean-ERP1", "enocean", 868_300_000), ("Eurochron-TH", "eurochron", 433_920_000)],
)
def test_sensor_plan_and_harvest(tmp_path, capsys, monkeypatch, model, packet, centre):
    rate = 500_000 if packet == "enocean" else 250_000
    if packet == "enocean":
        wave = np.r_[srd.erp1(), np.zeros(rate // 10), srd.erp1(bad=True)]
    else:
        wave, *_ = pulses.ppm(None, 36, 3, word=0x5E_10_3E_0D7)
    iq = np.pad(wave.astype(np.complex64), (rate // 5, rate))
    rng = np.random.default_rng(53)
    iq += (0.002 * (rng.standard_normal(len(iq)) + 1j * rng.standard_normal(len(iq)))).astype(
        np.complex64
    )
    folder = Folder(tmp_path / "scan")
    folder.make()
    capture = folder.recordings
    meta = write_scene(capture, "sensor", 0.8 * iq, centre, rate)
    source = capture / "sensor.sigmf-meta"
    program = tmp_path / "rtl_433"
    program.write_text(f"#!{sys.executable}\n# No extra reports from the external narrow reader.\n")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    reported = model
    run_tool = Context.run_tool

    def tool(self, argv, data, suffix, timeout):
        if argv[0] == "rtl_433":
            # rtl_433 is the scan's source of model hints. Deliberately include
            # no device payload; the selected native reader must read the IQ.
            return b"\n".join(
                json.dumps({"time": at, "model": reported, "mic": "CRC"}).encode()
                for at in (0.61, 0.66)
            )
        return run_tool(self, argv, data, suffix, timeout)

    monkeypatch.setattr(Context, "run_tool", tool)
    reader = f"packet-{packet}"
    plan = ["cluster-plan", str(capture), "--reader", reader]
    status = cli.main(plan)
    preview = capsys.readouterr()
    assert status == 0, f"matching sensor model did not reach its packet reader: {preview.err}"
    [channel] = json.loads(preview.out)["channels"]
    assert channel.endswith(f":{reader}")
    assert cli.main(["cluster-plan", str(capture)]) == 0
    assert channel in json.loads(capsys.readouterr().out)["channels"]
    with Reader(capture, meta) as recording:
        analysis = Examiner(recording, serial=True).run()
    with closing(Catalogue(folder.catalogue)) as db:
        ident = db.add_recording(meta, (capture / meta.file).stat().st_size)
        db.store(ident, analysis)
    assert cli.main(["cluster-plan", str(folder.catalogue), "--reader", reader]) == 0
    assert capsys.readouterr().out == preview.out
    out = tmp_path / "out"
    _harvest(out, source, channel)
    if packet == "enocean":
        [(protocol, ok, check, fields, _)] = _messages(out)
        assert (protocol, ok, check) == (packet, 1, "ERP1 CRC-8")
        assert fields["decoded"]["rorg"] == 0xA5
    else:
        assert not _messages(out)
        with closing(sqlite3.connect(out / "harvest.db")) as db:
            [fields] = [
                json.loads(row[0])
                for row in db.execute("SELECT fields FROM observations WHERE protocol='eurochron'")
            ]
        assert fields["facts"]["model"] == model and fields["facts"]["temperature_C"] == 21.5
        assert not fields.get("passed") and not fields.get("check")

    capsys.readouterr()
    reported = "Eurochron-EFTH800" if packet == "eurochron" else "Intertechno-Remote"
    assert cli.main(plan) == 1
    assert not capsys.readouterr().out
    manual = f"{centre}:{200000 if packet == 'enocean' else 24000}:{reader}"
    assert cli.main([*plan, "--channel", manual]) == 0
    assert json.loads(capsys.readouterr().out)["channels"] == [manual]

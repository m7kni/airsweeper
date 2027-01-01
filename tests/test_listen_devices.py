"""Generated channels through the private database option and offline channel bank."""

import json
import sqlite3
from contextlib import closing
from functools import partial

import numpy as np
import pytest
from scipy import signal

from airsweeper import cli
from airsweeper.listen_devices import DEVICES, packets
from airsweeper.synth import generators, lora, polled_fsk, qam_packet, srd, telemetry
from airsweeper.synth.scene import write_scene
from tests.test_clear_payload_readers import clear_broadcast_iq

CLEAR_MODES = ("ble-adv", "ieee802154", "dect", "ermes")


def generated(mode):
    if mode == "enocean":
        return np.pad(srd.erp1(), 6000), 500000
    if mode == "qam-10000":
        return np.pad(qam_packet.frame(np.random.default_rng(7)), 4000), qam_packet.RATE
    if mode == "polled-20000":
        return polled_fsk.polls(np.random.default_rng(7), 1.0), polled_fsk.RATE
    if mode == "pulse-12":
        return telemetry.pulse_train(np.random.default_rng(7)), telemetry.RATE
    if mode == "ffsk-3b28":
        return np.pad(telemetry.ffsk(np.random.default_rng(7)), 6000), telemetry.RATE
    if mode == "knx-rf":
        return np.pad(srd.knx(), 6000), 16 * 32768
    if mode == "lorawan":
        return np.pad(lora.packet([0, *range(22)], 7, 250000, 52), 5000), 500000
    if mode == "sigfox":
        x = signal.resample_poly(srd.sigfox_wave(np.random.default_rng(7), 3, 100, (4,)), 125, 2)
        phase = np.exp(2j * np.pi * 30000 * np.arange(len(x)) / 250000)
        return 0.35 * x * (phase + phase.conj()), 250000
    if mode == "lora":
        return np.pad(lora.packet(list(range(20)), 9, 250000, 43), 5000), 500000
    if mode == "wize-ld1200":
        return np.pad(telemetry.wize(np.random.default_rng(7)), (6000, 6000)), 48000
    gen = srd.zigbee(checked=True) if mode == "zigbee-subghz" else generators()[mode]
    return gen.make(np.random.default_rng(7), 1.0), int(gen.rate_hz)


@pytest.mark.parametrize(
    "mode",
    [
        "sigfox",
        "e9ca",
        "lora",
        "lorawan",
        "enocean",
        "knx-rf",
        "telemetry-crc8",
        "manchester-7812",
        "mbus-n-b",
        "ramses2",
        "mbus-2400",
        "wmbus",
        "wize-ld1200",
        "zigbee-subghz",
        "fhss-23000",
        "cc-76800",
        "si443x",
        "paired-fsk",
        "paired-2400",
        "v23-kermit",
        "zwave",
    ],
)
def test_command(tmp_path, mode):
    iq, rate = generated(mode)
    write_scene(tmp_path / "recordings", "test", np.asarray(iq, dtype="c8"), 440000000, rate)
    db = tmp_path / "store.db"
    args = [
        "listen",
        "440",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1
    assert not db.exists()
    counts = []
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(db)) as conn:
            rows = conn.execute(
                "SELECT protocol,passed,check_kind,sample_offset,fields FROM messages"
            ).fetchall()
            assert rows
            if mode == "sigfox":
                assert len(rows) == 2
                assert {json.loads(row[-1])["event_index"] for row in rows} == {-30000, 30000}
            for protocol, passed, check, sample, fields in rows:
                assert protocol == mode and passed == 1 and check and 0 <= sample < len(iq)
                assert json.loads(fields)["decoder"].startswith("listen_")
                if mode in ("enocean", "knx-rf"):
                    assert json.loads(fields)["decoded"]["parties"][0]["role"] == "sender"
                if mode == "lorawan":
                    data = json.loads(fields)["decoded"]
                    assert data["message_type"] == "join-request"
                    assert data["device_eui"] == "0f0e0d0c0b0a0908"
                if mode == "lora":
                    data = json.loads(fields)["decoded"]
                    assert check == "LoRa PHY CRC-16"
                    assert data["network"] == "meshtastic"
                    assert data["packet_id"] == 0x0B0A0908
                    assert "body_hex" not in data
            counts.append(len(rows))
    assert counts[0] == counts[1]


@pytest.mark.parametrize("mode", CLEAR_MODES)
def test_clear_broadcast_private_store_and_harvest(tmp_path, mode):
    from airsweeper.harvest import decode, parse
    from airsweeper.model import Certainty

    signal_iq, rate, hz, width, count = clear_broadcast_iq(mode)
    iq = np.pad(signal_iq, (rate // 25, rate // 10)).astype("c8")
    folder = tmp_path / "recordings"
    meta = write_scene(folder, "clear", iq, hz, rate)
    db = tmp_path / "store.db"
    args = [
        "listen",
        str(hz / 1_000_000),
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1 and not db.exists()
    assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(db)) as conn:
        stored = conn.execute(
            "SELECT protocol,passed,check_kind,raw,text,fields FROM messages"
        ).fetchall()
    assert len(stored) == count
    assert all(
        p == mode and ok == 1 and check and raw is not None and text is None
        for p, ok, check, raw, text, _ in stored
    )
    fields = [json.loads(row[-1])["decoded"] for row in stored]
    assert all("frame_hex" in row for row in fields)
    if mode == "ble-adv":
        assert fields[0]["local_name"] == "QA"
        assert fields[0]["parties"][0]["scheme"] == "ble-addr"
    elif mode == "ieee802154":
        assert fields[0]["mac"]["source"] == "1312"
        assert fields[0]["parties"][0]["scheme"] == "802.15.4-short"
    elif mode == "dect":
        assert fields[0]["parties"][0]["scheme"] == "dect-rfpi"
        assert "rfpi" in fields[0] and "pari" in fields[0] and "fpn" in fields[0]
    elif mode == "ermes":
        assert fields[0]["addresses"] == [0x12345] and len(fields[0]["messages"]) == 1
    # A successful wire check does not prove the recording-level noise bound.
    assert all(row["certainty"] == "measured" for row in fields), (
        "checked clear broadcasts must stay measured"
    )

    requests = parse([f"{hz}:{width}:packet-{mode}"])
    for retain in (False, True):
        work = decode.Work(folder / "clear.sigmf-meta", meta, requests, 0, False, tmp_path, retain)
        rows, errors, _, _ = decode.scan(work, None)
        assert not errors
        [result] = rows.values()
        assert (result.state, result.certainty, result.frames) == (
            "found",
            Certainty.MEASURED,
            count,
        )
        if not retain:
            assert not result.output
            continue
        events = [item for kind, item in result.output if kind == "messages"]
        assert len(events) == count
        assert all(item["passed"] and item["certainty"] == "measured" for item in events)
        actual = [item["decoded"] for item in events]
        assert sorted(json.dumps(row, sort_keys=True) for row in actual) == sorted(
            json.dumps(row, sort_keys=True) for row in fields
        )


@pytest.mark.parametrize("first_all_checks", [False, True], ids=["single-check-trains", "mixed"])
def test_clear_broadcast_harvest_certainty_across_cuts(tmp_path, first_all_checks):
    from tests.test_clear_payload_readers import _dect_burst

    rate, hz, width = 4_608_000, 1_897_344_000, 1_728_000
    iq = np.zeros(3 * rate, np.complex64)
    expected = []
    # Two trains land in different harvest cuts but in the same minute row.
    # Even when all three wire checks pass, a cut is still only measured.
    for start, number, all_checks in ((0.2, 100, first_all_checks), (2.8, 200, False)):
        for burst in range(3):
            checked = all_checks or burst == 0
            wave = _dect_burst(0x8E, 0x6F0F000000 | (number + burst), corrupt=not checked)
            first = round(start * rate) + 201 + burst * 46_080
            iq[first : first + len(wave)] = wave
            if checked:
                expected.append(number + burst)
    write_scene(tmp_path, "trains", iq, hz, rate)
    source = tmp_path / "trains.sigmf-meta"

    for retain in (True, False):
        folder = tmp_path / ("retained" if retain else "summary")
        args = [
            "harvest",
            "--data",
            str(folder),
            "--jobs",
            "1",
            "--channel",
            f"{hz}:{width}:packet-dect",
        ]
        assert cli.main([*args, *(["--retain"] if retain else []), str(source)]) == 0
        with closing(sqlite3.connect(folder / "harvest.db")) as db:
            [(state, certainty, count)] = db.execute(
                "SELECT state,certainty,frames FROM harvest WHERE protocol='dect'"
            ).fetchall()
            frames = db.execute(
                "SELECT passed,check_kind,fields FROM messages WHERE protocol='dect' ORDER BY sample_offset"
            ).fetchall()
        assert state == "found" and count == len(expected)
        if retain:
            fields = [json.loads(row[2]) for row in frames]
            assert len({event["window_first"] for event in fields}) == 2
            assert all((passed, check) == (1, "DECT A-field R-CRC") for passed, check, _ in frames)
            assert [event["decoded"]["multiframe_number"] for event in fields] == expected
            assert all(event["certainty"] == event["decoded"]["certainty"] for event in fields)
            assert all(event["certainty"] == "measured" for event in fields), (
                "checked clear broadcasts must stay measured"
            )
        else:
            assert not frames
        assert certainty == "measured", "checked clear broadcasts must stay measured"


def test_802154_secured_frame_keeps_clear_header_without_raw_payload(tmp_path):
    from airsweeper.harvest import decode, parse
    from airsweeper.model import Certainty
    from tests.test_clear_payload_readers import _wp_frame

    sec_control = 0x9849
    sec_header = b"\x11\xcd\xab\x78\x56\x34\x12\x0d\x01\x02\x03\x04\x03"
    secret = b"SECRET!!"
    iq, _ = _wp_frame(sec_control, sec_header + secret + b"\xaa\xbb\xcc\xdd")
    rate, hz = 4_000_000, 2_405_000_000
    iq = np.pad(iq, (rate // 25, rate // 10)).astype("c8")
    folder = tmp_path / "recordings"
    meta = write_scene(folder, "sec", iq, hz, rate)
    db = tmp_path / "store.db"
    assert (
        cli.main(
            [
                "listen",
                str(hz / 1_000_000),
                "--mode",
                "ieee802154",
                "--data",
                str(tmp_path),
                "--out",
                str(tmp_path / "out"),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as conn:
        [(protocol, passed, check, raw, text, fields_json)] = conn.execute(
            "SELECT protocol,passed,check_kind,raw,text,fields FROM messages"
        ).fetchall()
    assert protocol == "ieee802154" and passed == 1 and check == "IEEE 802.15.4 FCS"
    assert raw is None and text is None
    decoded = json.loads(fields_json)["decoded"]
    assert "frame_hex" not in decoded
    assert decoded["mac"]["security_level"] == 5
    assert secret.hex() not in fields_json and "SECRET" not in fields_json
    assert len(decoded["parties"]) == 2

    requests = parse([f"{hz}:2000000:packet-ieee802154"])
    work = decode.Work(folder / "sec.sigmf-meta", meta, requests, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    [result] = rows.values()
    assert (result.state, result.certainty, result.frames) == ("found", Certainty.MEASURED, 1)
    [(_, event)] = result.output
    assert "frame_hex" not in event["decoded"] and secret.hex() not in repr(event)
    assert event["certainty"] == event["decoded"]["certainty"] == decoded["certainty"] == "measured"


def test_voice_slice_cannot_mask_wide_packet(tmp_path):
    iq, rate = generated("lora")
    recordings = tmp_path / "recordings"
    write_scene(recordings, "voice", np.zeros(48000, dtype="c8"), 440000000, 48000)
    # Offset the packet by 50 kHz to exercise the wider bank's oscillator.
    z = iq * np.exp(2j * np.pi * 50000 * np.arange(len(iq)) / rate)
    write_scene(recordings, "wide", z.astype("c8"), 439950000, rate)
    db = tmp_path / "output.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--mode",
                "lora",
                "--data",
                str(tmp_path),
                "--out",
                str(tmp_path / "out"),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM messages WHERE protocol='lora'").fetchone() == (
            1,
        )


def test_repeated_frames_in_one_burst(tmp_path):
    from datetime import datetime

    rate = 240000
    frame = srd.e9ca(np.random.default_rng(11))
    iq = np.pad(np.tile(frame, 2), 12000)
    write_scene(tmp_path / "recordings", "test", iq.astype("c8"), 440000000, rate)
    db = tmp_path / "store.db"
    args = [
        "listen",
        "440",
        "--mode",
        "e9ca",
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
        "--save-data",
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT sample_offset,utc,fields FROM messages ORDER BY sample_offset"
        ).fetchall()
    assert len(rows) == 2
    a, b = rows
    assert json.loads(a[2])["decoded"] == json.loads(b[2])["decoded"]
    assert abs(b[0] - a[0] - len(frame)) < 48
    elapsed = (datetime.fromisoformat(b[1]) - datetime.fromisoformat(a[1])).total_seconds()
    assert elapsed == pytest.approx(len(frame) / rate, abs=0.0002)


@pytest.mark.parametrize(
    "mode",
    [
        "cc-50000",
        "cc-76800",
        "manchester-7812",
        "repeated-ppm",
        "fsk-30000",
        "fsk-2504",
        "polled-20000",
        "pulse-12",
        "ffsk-3b28",
    ],
)
def test_coherent_and_observations(tmp_path, mode):
    from airsweeper.synth import cc50, pulses

    rng = np.random.default_rng(7)
    if mode == "cc-50000":
        g = cc50.GENERATORS[0]
        iq, rate = g.make(rng, 1.0), int(g.rate_hz)
    elif mode == "repeated-ppm":
        iq, rate = pulses.ppm(rng, 36, 3)
    elif mode == "fsk-30000":
        iq, rate = pulses.fsk(rng, 25)
    else:
        iq, rate = generated(mode)
    write_scene(tmp_path / "recordings", "test", iq.astype("c8"), 440000000, rate)
    db = tmp_path / "store.db"
    args = [
        "listen",
        "440",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
        "--save-data",
    ]
    for _ in range(2):
        assert cli.main(args) == 0
        with closing(sqlite3.connect(db)) as conn:
            rows = conn.execute(
                "SELECT passed,raw,fields FROM messages WHERE protocol=?", (mode,)
            ).fetchall()
            checked = sum(row[0] == 1 for row in rows)
            partial = sum(row[0] is None for row in rows)
            observed = conn.execute(
                "SELECT count(*) FROM observations WHERE protocol=?", (mode,)
            ).fetchone()[0]
            if mode in {"cc-50000", "cc-76800", "manchester-7812", "fsk-30000"}:
                assert checked > 0 and partial == 0 and observed == 0
            elif mode == "ffsk-3b28":
                assert checked == partial == 0 and observed > 0
            else:
                assert checked == 0 and partial > 0 and observed == 0
            for _, raw, fields in rows:
                item = json.loads(fields)
                assert raw.hex() == item["decoded"]["frame_hex"]
                if mode in {"cc-50000", "cc-76800"}:
                    assert isinstance(item["decoded"]["sync_word"], int)
                    assert item["check"] == "CRC-16/CMS"
                if mode == "manchester-7812":
                    assert item["check"] == "CRC-8"
                    assert "payload_hex" in item["decoded"]
                if mode == "fsk-30000":
                    assert item["check"] == "CRC-8/MAXIM-DOW"
                    assert "payload_hex" in item["decoded"]
                if item["passed"] is None:
                    assert item["partial_decode"]["reason"] in {"no_check", "repeat_only"}


@pytest.mark.parametrize("continuous", [True, False])
def test_packets_after_survey_limit(continuous):
    rate = 240000
    frame = srd.e9ca(np.random.default_rng(11))
    iq = np.zeros(2 * rate, "c8")
    if continuous:
        iq[:] = 1
    iq[rate // 20 : int(1.6 * rate)] = 1
    for start in [0.6, 0.99, 1.35]:
        at = round(start * rate)
        iq[at : at + len(frame)] = frame
    times = [t for t, *_ in packets(iq, rate, "e9ca")]
    assert times == pytest.approx([0.6, 0.99, 1.35], abs=0.0003)


@pytest.mark.parametrize("mode", ["sensor-rtl433", "flex"])
@pytest.mark.parametrize("timeout", [True, False])
def test_external_retry(tmp_path, monkeypatch, mode, timeout):
    import subprocess

    from airsweeper.synth import paging

    program = "multimon-ng" if mode == "flex" else "rtl_433"
    tools = tmp_path / "tools"
    tools.mkdir()
    launcher = tools / program
    launcher.write_text("#!/bin/sh\nexit 99\n")
    launcher.chmod(0o700)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "no-extras"))
    attempts = []

    def external(cmd, **kwargs):
        assert cmd[0] == program
        if mode == "flex":
            assert kwargs["executable"] == str(launcher)
        attempts.append(cmd[0])
        if len(attempts) == 1:
            if timeout:
                raise subprocess.TimeoutExpired(cmd, 1)
            raise subprocess.CalledProcessError(2, cmd)
        return subprocess.CompletedProcess(cmd, 0, b"")

    monkeypatch.setattr(subprocess, "run", external)
    if mode == "flex":
        iq, rate = paging.make_flex(np.random.default_rng(1), 6), 48000
    else:
        iq, rate = np.ones(100000, "c8"), 1000000
    for i in range(2):
        write_scene(
            tmp_path / "recordings",
            f"sample{i}",
            iq,
            440000000,
            rate,
            start=f"2026-01-01T00:0{i}:00Z",
        )
    db = tmp_path / "store.db"
    args = [
        "listen",
        "440",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
        "--save-data",
    ]
    for result, expected in [(1, 1), (0, 0)]:
        assert cli.main(args) == result
        with closing(sqlite3.connect(db)) as conn:
            states = [
                json.loads(row[0])["retry"] for row in conn.execute("select batch from progress")
            ]
            assert len(states) == 2 and sum(map(bool, states)) == expected
    before = len(attempts)
    assert before >= 3
    assert cli.main(args) == 0 and len(attempts) == before


@pytest.mark.parametrize("shift", [0, 1, 7])
def test_wmbus_clock_after_channel_bank(tmp_path, shift):
    from airsweeper.listen import bank, recordings
    from airsweeper.storage import Folder

    iq, rate = generated("wmbus")
    folder = Folder(tmp_path)
    hz = 440000000
    write_scene(folder.recordings, "test", np.pad(iq, (shift, 0)), hz, rate)
    [(cut, channels)] = recordings.find(folder, [], [hz], None, None)
    x = np.concatenate([part[0] for part in bank.channels(cut, channels, 1, 500000)])
    rows = list(packets(x, 500000, "wmbus"))
    assert [r[0] for r in rows] == pytest.approx([0.05, 0.3957, 0.7178], abs=0.001)
    assert all(check == "EN 13757 CRC-16" and data["complete"] for _, check, data, *_ in rows)


@pytest.mark.parametrize("variant", ["T", "C", "S"])
@pytest.mark.parametrize("clock", [495000, 500000, 505000])
def test_wmbus_repeats_with_clock_error(variant, clock):
    from airsweeper.synth.scene import resample

    baud, sps = (32768, 24) if variant == "S" else (100000, 8)
    frame = srd.mbus_burst(np.random.default_rng(7), (variant,), sps, baud)
    iq = resample(frame, baud * sps, clock)
    rows = list(packets(np.pad(np.tile(iq, 2), 3000), 500000, "wmbus"))
    first, second = rows
    assert second[0] - first[0] == pytest.approx(len(iq) / 500000, abs=2 / baud)
    assert all(row[2]["variant"] == variant and row[2]["complete"] for row in rows)


def beacon_window_probe(mode):
    from airsweeper.synth.timebeacons import clock_iq, dgps_bits, msk_iq

    # Put an onset just before 60 s so a small leading pad moves it across
    # the seam. The stream contains multiple minutes or repeated RTCM headers.
    seam = 59.997
    if mode == "dgps":
        rate, baud = 6400, 100
        values = [(n + 7) % 8 for n in range(70)]
        lead = round(rate * (seam - (2 + 90 * 66) / baud))
        iq = msk_iq(dgps_bits(sequences=values), rate, baud, lead=lead)
        return iq, rate, lead / rate + (2 + 90 * np.arange(len(values))) / baud, values
    rate = 4000
    minutes = (
        (73, 11, 30, 4, 23, 58),
        (73, 11, 30, 4, 23, 59),
        (73, 12, 1, 5, 0, 0),
        (73, 12, 1, 5, 0, 1),
    )
    return (
        clock_iq(mode, rate, minutes, lead=seam),
        rate,
        seam + 60 * np.arange(len(minutes)),
        [58, 59, 0, 1],
    )


def window_probe(mode):
    from airsweeper.synth import cc50, listen_modes, pulses, sensors, uat

    if mode in CLEAR_MODES:
        iq, rate, _, _, _ = clear_broadcast_iq(mode)
        return iq, rate
    if mode in ("ads-b", "mode-s"):
        burst = listen_modes.flight(17) if mode == "ads-b" else listen_modes.replies()
        # The repeat straddles the 20 ms chunk edge. Its first Mode S reply
        # now has address evidence from the first burst's all-call reply.
        repeat = 80_000 - 600
        return np.concatenate([np.pad(burst, (0, repeat - len(burst))), burst]), 4_000_000
    if mode == "uat":
        return np.concatenate([uat.aircraft(), uat.ground(), uat.aircraft()]), uat.RATE
    rng = np.random.default_rng(7)
    if mode == "beacon-406":
        from airsweeper.synth.satellite import beacon

        return beacon(rng, 2), 24000
    if mode == "beacon-406-sgb":
        from tests.test_listen_sgb import RATE, waveform, word

        return np.pad(waveform(word()), RATE // 4), RATE
    if mode == "beacon-homing":
        t = np.arange(96000) / 48000
        hz = 1550 - (t * 3 % 1) * 1200
        return 1 + 0.8 * np.cos(2 * np.pi * np.cumsum(hz) / 48000), 48000
    if mode == "cc-50000":
        g = cc50.GENERATORS[0]
        return g.make(rng, 1.0), int(g.rate_hz)
    if mode == "repeated-ppm":
        return pulses.ppm(rng, 36, 3)
    if mode == "fsk-30000":
        return pulses.fsk(rng, 25)
    if mode == "tyre-rtl433":
        return generated("toyota-tpms")
    if mode == "sensor-rtl433":
        return np.pad(sensors.weather(rng), 10000), sensors.RATE
    if mode == "eurochron":
        # Repetition alone cannot certify data. This is an unrelated OOK train.
        return pulses.ppm(rng, 36, 3)
    if mode == "meshcore":
        return np.pad(lora.packet(list(range(20)), 8, 62500, 18), 5000), 125000
    return generated("lora" if mode == "meshtastic" else mode)


# Long navigation identifiers and DVB-T signalling own their sampling windows too.
CONTIGUOUS = {"space", "sondes", "nav_ident", "dme", "dvbt"}


@pytest.mark.parametrize(
    "mode", sorted(m for m, (family, _) in DEVICES.items() if family in CONTIGUOUS)
)
def test_external_reader_gets_one_contiguous_cut(mode, monkeypatch):
    from importlib import import_module

    family, rate = DEVICES[mode]
    reader = import_module("airsweeper.listen_" + family)
    seen = []

    def read(iq, fs, requested, **kwargs):
        seen.append((len(iq), fs, requested))
        yield 1.25, "generated", {"type": mode}

    monkeypatch.setattr(reader, "read", read)
    for pad in (0, 7, rate // 3):
        x = np.zeros(2 * rate + pad, "c8")
        assert list(packets(x, rate, mode)) == [
            (1.25, "generated", {"type": mode}, reader.NAME, reader.VERSION)
        ]
        assert seen.pop() == (len(x), rate, mode)
        assert not seen


# External decoders and amateur modems own the framing state for a whole cut.
@pytest.mark.parametrize(
    "mode",
    sorted(m for m, (family, _) in DEVICES.items() if family not in CONTIGUOUS | {"amateur"}),
)
def test_packet_windows(mode):
    """Same checked identities, including repeats, after moving the file boundary."""
    import shutil
    from collections import Counter

    from scipy.signal import resample_poly

    if mode in {
        "eurochron",
        "sensor-rtl433",
        "toyota-tpms",
        "tyre-rtl433",
        "x3d",
    } and not shutil.which("rtl_433"):
        pytest.skip("requires rtl_433")
    beacon = mode in {"msf60", "dcf77", "tdf162", "dgps"}
    starts, values = (), []
    if beacon:
        samples, rate, starts, values = beacon_window_probe(mode)
    else:
        samples, rate = window_probe(mode)
    target = DEVICES[mode][1]
    iq = resample_poly(np.asarray(samples, "c8"), target, rate)
    # A small background makes the burst boundaries independent of exact zeros.
    if mode in {"toyota-tpms", "x3d", "sensor-rtl433"}:
        rng = np.random.default_rng(19)
        iq += 0.001 * (rng.normal(size=len(iq)) + 1j * rng.normal(size=len(iq)))

    probe = partial(packets, hz=2_426_000_000) if mode == "ble-adv" else packets

    def checked(y, lead=0, packets=probe):
        rows = list(packets(y, target, mode))
        if beacon:
            expected_check = {
                "msf60": "odd parity",
                "dcf77": "even parity",
                "tdf162": "even parity and Hamming weight",
                "dgps": "RTCM word parity",
            }[mode]
            field = "sequence" if mode == "dgps" else "minute"
            assert [(check, d[field]) for _, check, d, *_ in rows] == [
                (expected_check, value) for value in values
            ]
            assert [delay - lead / target for delay, *_ in rows] == pytest.approx(
                starts, abs=0.0025 if mode == "dgps" else 0.015
            )
        if mode == "mode-s":
            # Five separate onsets, with the middle AP reply crossing the original seam.
            assert [delay - lead / target for delay, *_ in rows] == pytest.approx(
                [0.0011, 0.0021, 0.01995, 0.02095, 0.02195], abs=1e-6
            )
            assert [
                (check, fields["df"], fields.get("squawk")) for _, check, fields, *_ in rows
            ] == [
                ("CRC-24", 11, None),
                ("CRC-24/AP", 5, None),
                ("CRC-24/AP", 5, "1234"),
                ("CRC-24", 11, None),
                ("CRC-24/AP", 5, "1234"),
            ]
        result = Counter()
        for _, check, d, *_ in rows:
            if not check:
                assert d["certainty"] == "measured"
                result[("measured", d.get("modulation"))] += 1
                continue
            identity = d.get("frame_hex") or json.dumps(
                {
                    k: v
                    for k, v in d.items()
                    if k not in ("symbol_rate", "offset_hz", "snr_db", "level_db")
                },
                sort_keys=True,
            )
            result[check, identity] += 1
        return result

    expected = checked(iq)
    if mode == "eurochron":
        assert not expected
    else:
        assert expected
    if mode in CLEAR_MODES:
        # The short transmission straddles the one-second device window seam.
        assert sum(expected.values()) == (3 if mode == "dect" else 1)
        near_seam = target - len(iq) // 4
        assert checked(np.pad(iq, (near_seam, 0)), near_seam) == expected
    if mode in {"ads-b", "mode-s", "uat"}:
        # Mode S has two clean calls and three byte-identical AP replies. Only the
        # latter two replies have corroborated squawks; that does not change their bytes.
        counts = {"ads-b": [2] * 5, "mode-s": [2, 3], "uat": [1, 2]}
        assert sorted(expected.values()) == counts[mode]
    third = len(iq) // 3
    shifts = [(third, 0), (0, third), (7, 1)]
    if beacon:
        shifts.append((round(0.010 * target), 0))
    for lead, tail in shifts:
        assert checked(np.pad(iq, (lead, tail)), lead) == expected


def test_weak_transmissions_beside_a_louder_key_up():
    from scipy.signal import resample_poly

    rate = DEVICES["e9ca"][1]
    rng = np.random.default_rng(342)
    frame = resample_poly(srd.e9ca(rng), rate, 240000)
    iq = (0.001 * (rng.normal(size=rate) + 1j * rng.normal(size=rate))).astype("c8")
    for start in [rate // 5, rate * 4 // 5]:
        iq[start : start + len(frame)] += frame * 0.05
    iq[rate // 2 : rate // 2 + rate // 20] += 1
    for shift in [0, rate // 3, 7]:
        rows = list(packets(np.pad(iq, (shift, 0)), rate, "e9ca"))
        assert [t - shift / rate for t, *_ in rows] == pytest.approx([0.2, 0.8], abs=0.001)
        assert rows[0][2]["frame_hex"] == rows[1][2]["frame_hex"]

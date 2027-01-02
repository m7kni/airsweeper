"""Generated packets on the private reader and command paths."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from scipy import signal

from airsweeper import cli, listen_fields, listen_packet
from airsweeper.synth import hdlc
from airsweeper.synth.scene import write_scene


@pytest.mark.parametrize(
    ("make", "baud"), [(hdlc.ax25_1200, 1200), (hdlc.ax25_9600, 9600), (hdlc.aprs, 1200)]
)
def test_packet_fields(make, baud):
    rng = np.random.default_rng(21)
    iq = make(rng, 3)
    frames = list(listen_fields.packets(iq, 48000, "ax25"))
    assert len(frames) >= 2
    assert all(
        row["speed"] == baud and row["source"] and row["destination"] for _, _, row in frames
    )
    assert all(bool(row["aprs"]) == (make is hdlc.aprs) for _, _, row in frames)
    assert all(
        bytes.fromhex(row["frame_hex"]).endswith(bytes.fromhex(row["info_hex"]))
        for _, _, row in frames
    )
    assert not list(listen_fields.packets(rng.permutation(iq), 48000, "ax25"))
    shifted = iq * np.exp(2j * np.pi * 18000 / 48000 * np.arange(len(iq)))
    assert not list(listen_fields.packets(shifted, 48000, "ax25"))


@pytest.mark.parametrize("mode", ["ax25", "il2p", "fx25", "pocsag-512-batch"])
def test_packet_cli(tmp_path, capsys, mode):
    from airsweeper.synth.packet import generate
    from airsweeper.synth.paging import weak_batch

    rng = np.random.default_rng(7)
    if mode == "ax25":
        iq = hdlc.ax25_1200(rng, 3)
    elif mode == "pocsag-512-batch":
        iq = weak_batch(rng, 5, 1)
    else:
        iq = generate(rng, 2, fx=mode == "fx25")
    write_scene(tmp_path / "recordings", "test", iq, 440000000, 48000)
    path = tmp_path / "private" / "listen.db"
    args = [
        "listen",
        "440",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
        "--mode",
        mode,
    ]
    assert cli.main(args) != 0
    assert not path.exists()
    outputs = []
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(path)) as db:
            outputs.append(
                db.execute("select fields,raw from messages where passed=1 order by id").fetchall()
            )
    assert outputs[0] and outputs[0] == outputs[1]
    # AX.25 combines checked APRS fields with 9600-baud link callsigns.
    # #1643 AC3: AX.25 reader version 8 adds rich isolated partial frames.
    versions = {"ax25": 8, "il2p": 5, "fx25": 5, "pocsag-512-batch": 4}
    for fields, raw in outputs[0]:
        row = json.loads(fields)
        assert row["decoder_version"] == versions[mode]
        if mode == "pocsag-512-batch":
            if row["decoded"].get("type") == "batch":
                assert row["decoded"]["valid_words"] == 5
        else:
            assert bytes.fromhex(row["decoded"]["frame_hex"]) == raw
        if mode == "fx25":
            assert row["parties"] == [{"scheme": "callsign", "role": "sender", "value": "TEST2-1"}]
    assert "TEST1" not in str(capsys.readouterr())


@pytest.mark.parametrize("mode", ["ax25", "il2p", "fx25"])
def test_packet_cli_keeps_identical_receptions_once(tmp_path, mode):
    from tests.test_listen_channel import _aprs_burst
    from tests.test_listen_signalfix import _cli_database

    burst = _aprs_burst(mode)
    gap = np.zeros(4800, dtype=burst.dtype)
    iq = np.concatenate((burst, gap, burst))
    saved = None
    for samples in (iq, None):
        path = _cli_database(tmp_path, samples, mode)
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute(
                """SELECT m.event_key,m.raw,json_extract(m.fields,'$.sample_offset'),
                          p.latitude,p.longitude FROM messages m
                   JOIN positions p ON p.message=m.id WHERE m.passed=1 ORDER BY m.utc"""
            ).fetchall()
        first, second = rows
        assert first[0] != second[0] and first[1] and first[1] == second[1]
        assert second[2] - first[2] == pytest.approx(len(burst) + len(gap), abs=192)
        assert first[3:] == second[3:] == (0, 0)
        if saved is not None:
            assert rows == saved
        saved = rows


def test_g3ruh_keeps_both_link_parties_and_aprs_fields():
    connected = hdlc.ax25("TEST2", "TEST1", 0, 0xF0, b"Invented link message")
    position = hdlc.ax25("APZTST", "TEST1", 3, 0xF0, b"!0000.00N/00000.00E>090/010/A=001000")
    iq = hdlc.transmissions(
        np.random.default_rng(19), 1, lambda _: [connected, position], hdlc.g3ruh, 40
    )
    checked = {
        bytes.fromhex(row["frame_hex"]): row
        for _, check, row in listen_fields.packets(iq, hdlc.RATE, "ax25")
        if check == "AX.25 FCS and addresses" and row["speed"] == 9600
    }
    sender = {"scheme": "callsign", "role": "sender", "value": "TEST1-1"}
    receiver = {"scheme": "callsign", "role": "receiver", "value": "TEST2"}
    assert checked[connected]["parties"] == [sender, receiver]
    fix = checked[position]
    assert fix["parties"] == [sender]  # The APRS destination is not the recipient.
    assert (fix["report"]["latitude"], fix["report"]["longitude"]) == (0, 0)
    assert (fix["speed_kmh"], fix["course_deg"], fix["altitude_m"]) == (18.52, 90, 304.8)


def test_weak_batches():
    from airsweeper.listen_paging_batch import NAME, read
    from airsweeper.synth.paging import weak_batch

    rng = np.random.default_rng(4)
    x = weak_batch(rng, 5, 1)
    (batch,) = list(listen_fields.packets(x, 48000, "pocsag-512-batch"))
    assert [v["index"] for v in batch[2]["words"]] == list(range(5))
    assert batch[2]["sync_errors"] == 1
    assert not list(read(weak_batch(rng, 4, 1), 48000, NAME))
    shifted = x * np.exp(2j * np.pi * 12000 / 48000 * np.arange(x.size))
    assert not list(read(shifted, 48000, NAME))
    assert not list(read(rng.permutation(x), 48000, NAME))
    assert len(list(read(np.tile(x, 5), 48000, NAME))) == 5


@pytest.mark.parametrize("rate", [48000, 50000])
def test_short_aprs_in_wide_noise(rate):
    """A quiet channel between transmissions makes loud wideband FM noise."""
    rng = np.random.default_rng(21)
    raw = hdlc.ax25("APZTST", "TEST1", 3, 0xF0, b">TEST1 status text")
    bits = np.concatenate([np.tile(hdlc.FLAG, 12), hdlc.frame(raw), np.tile(hdlc.FLAG, 3)])
    burst = signal.resample_poly(hdlc.bell202(rng, bits), rate, 48000)
    iq = rng.standard_normal(6 * rate, dtype="f4").view("c8") * 0.04
    iq[rate : rate + burst.size] += burst
    (hit,) = list(listen_fields.packets(iq, rate, "ax25"))
    delay, _, row = hit
    assert delay == pytest.approx(1 + 96 / 1200, abs=1 / 1200)
    assert row["aprs"] and bytes.fromhex(row["frame_hex"]) == raw
    assert not list(listen_fields.packets(rng.permutation(iq), rate, "ax25"))


@pytest.mark.parametrize("baud", [300, 4800, 9600])
@pytest.mark.parametrize("rate", [48000, 50000])
def test_packet_bandwidth(baud, rate):
    rng = np.random.default_rng(19)
    raw = hdlc.plain_frames(rng)[0]
    bits = np.concatenate([np.tile(hdlc.FLAG, 12), hdlc.frame(raw), np.tile(hdlc.FLAG, 3)])
    if baud == 300:
        # SSB centred between the two tones, 200 Hz apart.
        levels = np.repeat(hdlc.nrzi(bits).astype(float) * 2 - 1, 48000 // baud)
        burst = hdlc.fm(levels * 100, 48000)
    else:
        burst = signal.resample_poly(hdlc.g3ruh(rng, bits), 9600, baud)
    burst = signal.resample_poly(burst, rate, 48000)
    iq = rng.standard_normal(8 * rate, dtype="f4").view("c8") * 0.04
    iq[rate : rate + burst.size] += burst
    (hit,) = list(listen_fields.packets(iq, rate, "ax25"))
    delay, _, row = hit
    assert delay == pytest.approx(1 + 96 / baud, abs=1 / baud + 1 / rate)
    assert row["speed"] == baud and bytes.fromhex(row["frame_hex"]) == raw
    assert not list(listen_fields.packets(rng.permutation(iq), rate, "ax25"))


def _ax25_burst(rng, raw, baud, rate=48000):
    bits = np.concatenate([np.tile(hdlc.FLAG, 12), hdlc.frame(raw), np.tile(hdlc.FLAG, 3)])
    if baud == 300:
        levels = np.repeat(hdlc.nrzi(bits).astype(float) * 2 - 1, rate // baud)
        burst = hdlc.fm(levels * 100, rate)
    elif baud == 1200:
        burst = hdlc.bell202(rng, bits)
    else:
        burst = signal.resample_poly(hdlc.g3ruh(rng, bits), 9600, baud)
    burst = signal.resample_poly(burst, rate, 48000)
    iq = rng.standard_normal(8 * rate, dtype="f4").view("c8") * 0.04
    iq[rate : rate + burst.size] += burst
    return iq


@pytest.mark.parametrize("baud", [300, 1200, 4800, 9600])
def test_non_aprs_ax25_parties_at_every_decoded_baud(baud):
    rng = np.random.default_rng(19)
    raw = hdlc.plain_frames(rng)[0]
    iq = _ax25_burst(rng, raw, baud)
    rows = list(listen_fields.packets(iq, 48000, "ax25"))
    assert rows
    _, check, row = next(hit for hit in rows if hit[2].get("speed") == baud)
    assert check == "AX.25 FCS and addresses" and not row["aprs"]
    assert row["parties"] == [
        {"scheme": "callsign", "role": "sender", "value": "TEST1-1"},
        {"scheme": "callsign", "role": "receiver", "value": "TEST2"},
    ]


@pytest.mark.parametrize("baud", [300, 1200, 2400, 4800, 9600])
def test_ax25_fields_emit_callsign_parties_at_every_baud(baud):
    raw = hdlc.plain_frames(np.random.default_rng(20))[0]
    row = listen_packet.fields(raw, baud)
    assert row is not None
    assert row["parties"] == [
        {"scheme": "callsign", "role": "sender", "value": "TEST1-1"},
        {"scheme": "callsign", "role": "receiver", "value": "TEST2"},
    ]


def test_ax25_ui_parties_omit_broadcast_destination():
    raw = hdlc.ax25("BEACON", "TEST1", 0x03, 0xF0, b"Mailbox TEST1")
    row = listen_packet.fields(raw, 1200)
    assert row is not None and row["type"] == "UI"
    assert row["parties"] == [
        {"scheme": "callsign", "role": "sender", "value": "TEST1-1"},
    ]

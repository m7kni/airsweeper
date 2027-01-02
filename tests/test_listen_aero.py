"""Invented output units for the external file-only 1200 bit/s Aero front end."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from io import BytesIO

import numpy as np
import pytest
from scipy.signal import fftconvolve

from airsweeper import cli, listen_aero, listen_fields, listen_space
from airsweeper.channel import Channel
from airsweeper.harvest import events, readers
from airsweeper.listen_aero import count_signal_units
from airsweeper.listen_readers import ReaderError
from airsweeper.model import Candidate, Span
from airsweeper.synth.scene import write_scene
from tests.test_listen import _tool

# The check bytes were computed independently using CRC-HQX with reflected input and output.
FIRST = b"0123456789\x16\x3c"
SECOND = b"abcdefghij\x55\xd0"
MODE = "inmarsat-aero-1200"
HZ = 1_500_000_000  # invented tune, not a channel list or station


def _wire(data: bytes) -> bytes:
    """Append CRC-16/X-25 check bytes computed in the test."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return data + (crc ^ 0xFFFF).to_bytes(2, "little")


def _odd(text: str) -> bytes:
    return bytes(ord(char) | (0x80 if ord(char).bit_count() % 2 == 0 else 0) for char in text)


def _acars_payload(
    text: str, *, label="B6", registration="TEST1A", block="A", more=False, ack="\x15"
) -> bytes:
    header = (
        b"\xff\xff\x01"
        + _odd("2")
        + _odd(registration.ljust(7))
        + _odd(ack)
        + _odd(label)
        + _odd(block)
        + b"\x02"
    )
    tail = bytes([0x97 if more else 0x83, 0, 0, 0x7F])
    return header + _odd(text) + tail


def _user_data_units(payload: bytes, *, aes_id=0x123456, ges_id=4, q_no=1, ref_no=2) -> list[bytes]:
    count = max(1, (len(payload) - 2 + 7) // 8)
    last_len = len(payload) - 2 - 8 * (count - 1)
    isu = (
        bytes(
            [
                0x71,
                (aes_id >> 16) & 0xFF,
                (aes_id >> 8) & 0xFF,
                aes_id & 0xFF,
                ges_id,
                (q_no << 4) | ref_no,
                count & 0x3F,
                last_len << 4,
            ]
        )
        + payload[:2]
    )
    units = [_wire(isu)]
    chunks = [payload[2 + index * 8 : 2 + (index + 1) * 8] for index in range(count - 1)]
    chunks.append(payload[2 + (count - 1) * 8 :].ljust(8, b"\0"))
    for index, chunk in enumerate(chunks):
        seq_no = count - 1 - index
        units.append(_wire(bytes([0xC0 | seq_no, (q_no << 4) | ref_no]) + chunk))
    return units


def _system_table_index() -> bytes:
    return _wire(bytes([0x0A, 3, (1 << 2) | 2, (2 << 2) | 2, 3 << 2, 4 << 2, 5 << 2, 6 << 2, 0, 1]))


def _wave():
    """One invented Aero 1200 bit/s baseband fixture, independent of the adapter."""
    bits = np.unpackbits(np.frombuffer(FIRST * 6, dtype=np.uint8), bitorder="little")
    lfsr, state = 0x4D4B, 0
    coded = []
    for bit in bits:
        feedback = (lfsr ^ (lfsr >> 14)) & 1
        lfsr = ((lfsr << 1) | feedback) & 0x7FFF
        state = ((state << 1) | (int(bit) ^ feedback)) & 0x7F
        coded.extend((state & polynomial).bit_count() & 1 for polynomial in (109, 79))
    interleaved = np.empty((2, 9, 64), dtype=np.uint8)
    interleaved[:, :, np.arange(64) * 27 % 64] = np.array(coded, np.uint8).reshape(2, 9, 64)
    sync = [int(bit) for bit in "11100001010110101110100010010011"]
    frame = np.r_[sync, np.zeros(16), interleaved.transpose(0, 2, 1).ravel()]
    # Each bit turns the carrier a quarter turn, one way or the other. The pulses are
    # root raised cosine with a roll-off of 0.4, 125 steps a symbol before the cut to 50 kS/s.
    symbols = np.exp(0.5j * np.pi * np.cumsum(np.tile(frame * 2 - 1, 7)))
    t = np.arange(-1500, 1501) / 125 + 1e-9
    pulse = np.sin(0.6 * np.pi * t) + 1.6 * t * np.cos(1.4 * np.pi * t)
    pulse /= np.pi * t * (1 - (1.6 * t) ** 2)
    steps = np.zeros(symbols.size * 125, complex)
    steps[::125] = symbols
    return (0.4 * fftconvolve(steps, pulse, "same")[::3]).astype("c8")


@pytest.fixture
def satframe(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(
        tmp_path,
        "satframe",
        f"""import errno, json, socket, sys
from pathlib import Path
assert sys.argv[1:] == ['inmarsat_aero_12']
assert Path('in.f32').stat().st_size == 8 * 350000
settings = json.loads((Path.home() / '.config/satdump/settings.json').read_text())
assert settings['satdump_general']['kepler_update_interval']['value'] == 'Never'
try:
    socket.socket()
except OSError as error:
    assert error.errno == errno.EPERM
else:
    raise AssertionError('the Aero adapter can open sockets')
Path('nested').mkdir()
Path('nested/frame.frm').write_bytes({(FIRST + b"!" + FIRST[1:] + SECOND[:-1])!r})
Path('next.frm').write_bytes({SECOND!r})
print('invented decoder log that must not escape')
""",
    )


def _install_adapter(tmp_path, monkeypatch, units: bytes):
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(
        tmp_path,
        "satframe",
        f"""from pathlib import Path
assert Path('in.f32').is_file()
Path('frame.frm').write_bytes({units!r})
""",
    )


def _install_helper(tmp_path, label, text, result, *, direction="u"):
    _tool(
        tmp_path,
        "decode_acars_apps",
        f"""import json, sys
assert sys.argv[1:] == []
assert sys.stdin.read() == {f"{direction} {label} {text}\n"!r}
print({text!r})
print({json.dumps(result)!r})
""",
    )


def _listen_cli(tmp_path, monkeypatch, iq):
    monkeypatch.delenv("AIRSWEEPER_DMR_KEYRING", raising=False)
    write_scene(tmp_path / "recordings", "invented", iq, HZ, 50_000)
    db = tmp_path / "result.db"
    assert (
        cli.main(
            [
                "listen",
                "1500",
                "--mode",
                MODE,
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
        rows = conn.execute(
            "SELECT protocol,passed,check_kind,fields,raw FROM messages ORDER BY id"
        ).fetchall()
        positions = conn.execute("SELECT format,latitude,longitude FROM positions").fetchall()
    assert all(
        (protocol, passed, check) == (MODE, 1, "Aero signal unit CRC-16")
        for protocol, passed, check, _, _ in rows
    )
    return (
        [json.loads(fields)["decoded"] for _, _, _, fields, _ in rows],
        positions,
        [raw for *_, raw in rows],
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
def test_aero_cli_uses_file_adapter_and_saves_checked_units(
    satframe, tmp_path, monkeypatch, capsys
):
    assert cli.main(["listen", "modes"]) == 0
    supported = capsys.readouterr().out.split()
    assert set(listen_aero.MODES) <= set(supported)
    decoded, positions, raw = _listen_cli(tmp_path, monkeypatch, _wave())
    assert len(decoded) == 2 and not positions
    assert {row["frame_hex"] for row in decoded} == {FIRST.hex(), SECOND.hex()}
    assert {row["packet_type"] for row in decoded} == {0x30, 0x61}
    assert all(row["timing"] == "window" for row in decoded)
    assert raw == [FIRST, SECOND]
    captured = capsys.readouterr()
    assert "invented decoder log" not in captured.out + captured.err


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
def test_aero_harvest_reader_resamples_a_tuned_cut(satframe, tmp_path):
    name = f"packet-{MODE}"
    assert tuple(readers.tools([name])) == ((name, "satframe", True),)
    iq = _wave()[::2].copy()
    meta = write_scene(tmp_path / "recordings", "invented", iq, HZ, 25_000)
    span = Span(0.0, 7.0)
    candidate = Candidate(0, HZ - 1_000, HZ + 1_000, HZ, 20, 0, 1, (span,))
    rows, _ = events.packets(meta, Channel(candidate, 25_000, iq, (span,), 1e-4), name, True)
    assert [group for group, _ in rows] == ["messages", "messages"]
    decoded = [item["decoded"] for _, item in rows]
    assert all(item["passed"] and item["timing"] == "window" for _, item in rows)
    assert {row["frame_hex"] for row in decoded} == {FIRST.hex(), SECOND.hex()}
    assert all(row["time_window_s"] == 7.0 for row in decoded)


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
def test_aero_reports_missing_adapter_even_if_stock_satdump_is_present(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(tmp_path, "satdump", "raise AssertionError('stock SatDump is not the file adapter')")
    with pytest.raises(ReaderError, match="satframe, the file-only SatDump Aero adapter"):
        list(listen_space.read(np.zeros(50_000, "c8"), 50_000, MODE))


@pytest.mark.skipif(
    os.getenv("AIRSWEEPER_TEST_AERO_ADAPTER") != "1",
    reason="explicit check for the coordinator with the file-only SatDump adapter installed",
)
def test_real_adapter_on_invented_aero(tmp_path, monkeypatch):
    decoded, _, _ = _listen_cli(tmp_path, monkeypatch, _wave())
    assert decoded


def test_parser_retains_verified_units_and_decodes_system_table(tmp_path):
    damaged = b"!" + FIRST[1:]
    (tmp_path / "units.frm").write_bytes(_system_table_index() + damaged + SECOND)
    rows = list(listen_aero.parse_output(tmp_path))
    assert [row["frame_hex"] for row in rows] == [_system_table_index().hex(), SECOND.hex()]
    table = rows[0]
    assert table["variant"] == "system-table-index"
    assert table["packet_name"] == "AES System Table Broadcast (Index)"
    assert table["revision_number"] == 3
    assert (
        table["initial_seq_no_of_a2_31_partial"],
        table["initial_seq_no_of_a2_32_33_partial"],
        table["initial_seq_no_of_a2_34_partial"],
        table["initial_seq_no_of_a2_31_complete"],
        table["initial_seq_no_of_a2_32_33_complete"],
        table["initial_seq_no_of_a2_34_complete"],
    ) == (1, 2, 3, 4, 5, 6)
    assert table["has_eirp_table_complete"] is True
    assert table["has_eirp_table_partial"] is True
    assert table["has_spot_beam_series"] is True
    assert rows[1]["packet_type"] == 0x61 and rows[1]["frame_hex"] == SECOND.hex()


def test_aero_acars_and_adsc_persist_through_listen_cli(tmp_path, monkeypatch):
    text = "TEST.ADS.TEST01"
    payload = _acars_payload(text)
    units = _system_table_index() + b"".join(_user_data_units(payload))
    _install_adapter(tmp_path, monkeypatch, units)
    adsc = {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]}
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": adsc,
    }
    _install_helper(tmp_path, "B6", text, {"arinc622": envelope})
    decoded, positions, raw = _listen_cli(tmp_path, monkeypatch, _wave())
    assert len(decoded) == len(units) // 12
    assert set(raw) == {units[index : index + 12] for index in range(0, len(units), 12)}
    by_frame = {row["frame_hex"]: row for row in decoded}
    last = by_frame[units[-12:].hex()]
    assert last["payload_hex"] == payload.hex()
    assert last["direction"] == "uplink"
    assert last["registration"] == "TEST1A"
    assert last["label"] == "B6"
    assert last["block_id"] == "A"
    assert last["text"] == text
    assert last["application"] == "adsc"
    assert last["arinc622"] == envelope
    assert last["latitude"] == -0.5 and last["longitude"] == 0.25
    assert last["altitude_m"] == pytest.approx(121.92)
    assert last["parties"] == [
        {"role": "receiver", "scheme": "registration", "value": "TEST1A"},
        {"role": "sender", "scheme": "ground-station", "value": "TEST"},
    ]
    assert positions == [("aero", -0.5, 0.25)]


def test_aero_ack_control_character_is_decoded(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "TEST.ADS.TEST01"
    payload = _acars_payload(text, ack="\x06")
    assert payload[11] == 0x86
    units = _user_data_units(payload)
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    adsc = {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]}
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": adsc,
    }
    _install_helper(tmp_path, "B6", text, {"arinc622": envelope})
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(units)
    last = rows[-1]
    assert last["ack"] == "^"
    assert last["registration"] == "TEST1A"
    assert last["label"] == "B6" and last["block_id"] == "A"
    assert last["text"] == text
    assert last["application"] == "adsc"
    assert last["arinc622"] == envelope


def test_aero_cpdlc_application_is_retained(tmp_path, monkeypatch):
    text = "TEST.AT1.TEST01"
    payload = _acars_payload(text, label="BA")
    units = b"".join(_user_data_units(payload))
    _install_adapter(tmp_path, monkeypatch, units)
    cpdlc = {"err": False, "header": {"msg_id": 2}, "msg_elements": [{"dM0": None}]}
    envelope = {
        "msg_type": "fans1a_cpdlc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "cpdlc": cpdlc,
    }
    _install_helper(tmp_path, "BA", text, {"arinc622": envelope})
    rows = list(listen_space.read(_wave(), 50_000, MODE))
    last = rows[-1][2]
    assert last["application"] == "cpdlc"
    assert last["arinc622"] == envelope
    assert last["text"] == text
    assert last["frame_hex"] == units[-12:].hex()


def test_aero_interleaved_messages_keep_their_contexts(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    text_a = "TEST.ADS.TEST01"
    text_b = "TEST.ADS.TEST02"
    envelope_a = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]},
    }
    envelope_b = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST2B",
        "adsc": {"err": False, "tags": [{"basic_report": {"lat": -0.25, "lon": 0.5, "alt": 300}}]},
    }
    units_a = _user_data_units(_acars_payload(text_a, registration="TEST1A"), q_no=1, ref_no=2)
    units_b = _user_data_units(_acars_payload(text_b, registration="TEST2B"), q_no=2, ref_no=3)
    units = []
    for index in range(max(len(units_a), len(units_b))):
        if index < len(units_a):
            units.append(units_a[index])
        if index < len(units_b):
            units.append(units_b[index])
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    helper = f"""import json, sys
text = sys.stdin.read().split(" ", 2)[2].strip()
print(text)
if text == {text_a!r}:
    print(json.dumps({{"arinc622": {envelope_a!r}}}))
elif text == {text_b!r}:
    print(json.dumps({{"arinc622": {envelope_b!r}}}))
else:
    raise AssertionError(text)
"""
    _tool(tmp_path, "decode_acars_apps", helper)
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(units)
    finals = {row["registration"]: row for row in rows if "registration" in row}
    assert set(finals) == {"TEST1A", "TEST2B"}
    assert finals["TEST1A"]["text"] == text_a
    assert finals["TEST2B"]["text"] == text_b
    assert finals["TEST1A"]["application"] == "adsc"
    assert finals["TEST2B"]["application"] == "adsc"
    assert finals["TEST1A"]["arinc622"] == envelope_a
    assert finals["TEST2B"]["arinc622"] == envelope_b


def test_aero_acars_blocks_reassemble_before_application_decode(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "TEST.ADS.TEST01"
    first_text, second_text = "TEST.", "ADS.TEST01"
    units = _user_data_units(_acars_payload(first_text, block="A", more=True)) + _user_data_units(
        _acars_payload(second_text, block="B", more=False), q_no=1, ref_no=3
    )
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    adsc = {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]}
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": adsc,
    }
    _install_helper(tmp_path, "B6", text, {"arinc622": envelope})
    rows = list(listen_aero.parse_output(tmp_path))
    assert [row["frame_hex"] for row in rows] == [unit.hex() for unit in units]
    finals = [row for row in rows if "registration" in row]
    assert len(finals) == 2
    assert finals[0]["block_id"] == "A" and finals[0]["more"] is True
    assert finals[0]["text"] == first_text
    assert finals[1]["block_id"] == "B" and finals[1]["more"] is False
    assert finals[1]["text"] == text
    assert finals[1]["application"] == "adsc"
    assert finals[1]["arinc622"] == envelope
    assert finals[1]["latitude"] == -0.5 and finals[1]["longitude"] == 0.25
    assert finals[1]["altitude_m"] == pytest.approx(121.92)
    assert finals[1]["position_format"] == "aero"


def test_aero_unmatched_ssu_does_not_invalidate_weather_message(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "INVENTED WEATHER REPORT WITH MANY WORDS"
    units = _user_data_units(_acars_payload(text))
    stray = _user_data_units(_acars_payload("OTHER"), q_no=2, ref_no=3)[1]
    units.insert(1, stray)
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(units)
    good = [row for row in rows if row.get("text") == text]
    assert len(good) == 1
    assert good[0]["registration"] == "TEST1A"
    assert "incomplete" not in good[0]
    stray_rows = [row for row in rows if row.get("q_no") == 2 and row.get("ref_no") == 3]
    assert len(stray_rows) == 1
    assert stray_rows[0]["variant"] == "user-data-ssu"
    assert stray_rows[0]["incomplete"] is True
    assert "text" not in stray_rows[0]


def test_counts_only_complete_checked_units_from_a_file(tmp_path):
    frames = tmp_path / "invented.frm"
    damaged = b"!" + FIRST[1:]
    frames.write_bytes(FIRST + damaged + SECOND + SECOND[:-1])
    with frames.open("rb") as stream:
        assert count_signal_units(stream, bit_rate=1_200) == 2


def test_bad_alignment_is_not_a_scan_for_embedded_units():
    assert count_signal_units(BytesIO(b"!" + FIRST + SECOND), bit_rate=1_200) == 0


def test_invented_noise_is_not_checked_signalling():
    for seed in range(16):
        noise = np.random.default_rng(seed).bytes(12 * 24)
        assert count_signal_units(BytesIO(noise), bit_rate=1_200) == 0


def test_other_rates_are_not_supported():
    with pytest.raises(ValueError, match="unsupported Aero bit rate"):
        count_signal_units(BytesIO(FIRST), bit_rate=2400)


def test_aero_opaque_payload_withholds_every_fragment(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    clear_text = "TEST.ADS.TEST01"
    clear_units = _user_data_units(_acars_payload(clear_text))
    opaque_units = _user_data_units(_acars_payload("OHMAVEVTVA==", label="H1"))
    trailing_units = _user_data_units(_acars_payload(clear_text, registration="TEST2B"))
    _install_helper(
        tmp_path,
        "H1",
        "OHMAVEVTVA==",
        {"ohma": {"err": 0, "sym_key": [0], "text": "DISCARD"}},
    )
    (tmp_path / "units.frm").write_bytes(b"".join(clear_units + opaque_units + trailing_units))
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(clear_units + opaque_units + trailing_units)
    clear_count = len(clear_units)
    opaque_end = clear_count + len(opaque_units)
    for row in rows[clear_count:opaque_end]:
        assert row["protected"] is True
        assert "frame_hex" not in row and "payload_hex" not in row and "text" not in row
        assert row["header_hex"] and row["packet_type"] and row["packet_name"]
        assert row["variant"] in ("user-data-isu", "user-data-ssu")
        assert "aes_id" in row or {"seq_no", "q_no", "ref_no"} <= row.keys()
        assert "incomplete" not in row
    final_opaque = rows[opaque_end - 1]
    assert final_opaque["registration"] == "TEST1A" and final_opaque["label"] == "H1"
    for row in rows[:clear_count]:
        assert "frame_hex" in row and "protected" not in row and "incomplete" not in row
        assert "header_hex" not in row
    assert rows[clear_count - 1]["text"] == clear_text
    assert rows[clear_count - 1]["payload_hex"]
    for row in rows[opaque_end:]:
        assert "frame_hex" in row and "protected" not in row and "incomplete" not in row
    assert rows[-1]["text"] == clear_text and rows[-1]["registration"] == "TEST2B"


def test_aero_protected_payload_withheld_across_missing_acars_block(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    first_text, second_text = "OHMAVE", "VTVA=="
    text = first_text + second_text
    _install_helper(
        tmp_path,
        "H1",
        text,
        {"ohma": {"err": 0, "sym_key": [0], "text": "DISCARD"}},
    )
    units = _user_data_units(
        _acars_payload(first_text, label="H1", block="A", more=True)
    ) + _user_data_units(_acars_payload(second_text, label="H1", block="D"), q_no=1, ref_no=3)
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(units)
    for row in rows:
        assert row["protected"] is True
        assert row["incomplete"] is True
        assert not {"frame_hex", "payload_hex", "text"} & row.keys()
        assert row["header_hex"]
        retained = json.dumps(row)
        assert first_text not in retained and second_text not in retained


def test_aero_protected_payload_withheld_when_incomplete_chain_finishes(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    first_text, second_text, final_text = "OHMA", "VE", "VTVA=="
    text = first_text + second_text + final_text
    _install_helper(
        tmp_path,
        "H1",
        text,
        {"ohma": {"err": 0, "sym_key": [0], "text": "DISCARD"}},
    )
    units = (
        _user_data_units(
            _acars_payload(first_text, label="H1", block="A", more=True), q_no=1, ref_no=2
        )
        + _user_data_units(
            _acars_payload(second_text, label="H1", block="C", more=True), q_no=1, ref_no=3
        )
        + _user_data_units(_acars_payload(final_text, label="H1", block="D"), q_no=1, ref_no=4)
    )
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(units)
    for row in rows:
        assert row["protected"] is True
        assert row["incomplete"] is True
        assert not {"frame_hex", "payload_hex", "text"} & row.keys()
        assert row["header_hex"]
        retained = json.dumps(row)
        assert (
            first_text not in retained
            and second_text not in retained
            and final_text not in retained
        )


@pytest.mark.parametrize("damage", ["missing-middle", "missing-final", "mismatch-ref"])
def test_aero_incomplete_fragments_do_not_decode_text(tmp_path, damage):
    text = "INVENTED WEATHER REPORT WITH MANY WORDS"
    units = _user_data_units(_acars_payload(text))
    if damage == "missing-middle":
        del units[2]
    elif damage == "missing-final":
        units = units[:-1]
    else:
        raw = units[2][:10]
        altered = raw[:1] + bytes([((raw[1] >> 4) ^ 1) << 4 | (raw[1] & 0x0F)]) + raw[2:]
        units[2] = _wire(altered)
    valid_units = _user_data_units(_acars_payload("CLEAR MESSAGE AFTER"))
    (tmp_path / "units.frm").write_bytes(b"".join(units + valid_units))
    rows = list(listen_aero.parse_output(tmp_path))
    invalid, valid = rows[: len(units)], rows[len(units) :]
    assert len(invalid) == len(units) and len(valid) == len(valid_units)
    for row in invalid:
        assert row["incomplete"] is True
        assert "text" not in row and "payload_hex" not in row and "registration" not in row
        assert "frame_hex" in row and row["packet_type"]
    assert all("text" not in row for row in invalid)
    assert all("incomplete" not in row for row in valid)
    assert valid[-1]["text"] == "CLEAR MESSAGE AFTER"


@pytest.mark.parametrize(
    ("mode", "rate"),
    [
        ("inmarsat-aero-600", 600),
        ("inmarsat-aero-1200", 1_200),
        ("inmarsat-aero-10500", 10_500),
    ],
)
def test_each_aero_rate_keeps_checked_units(tmp_path, mode, rate):
    damaged = b"!" + FIRST[1:]
    (tmp_path / "units.frm").write_bytes(FIRST + damaged + SECOND)
    rows = list(listen_aero.parse_output(tmp_path, mode=mode))
    assert [row["frame_hex"] for row in rows] == [FIRST.hex(), SECOND.hex()]
    assert all(row["bit_rate"] == rate for row in rows)
    assert all(row["direction"] == "downlink" and row["channel_type"] for row in rows)
    assert all("aircraft_address" not in row for row in rows)


def test_aero_aircraft_address_is_kept_across_rates(tmp_path):
    units = _user_data_units(_acars_payload("INVENTED TEXT", registration="TEST1A"))
    for mode, rate in (
        ("inmarsat-aero-600", 600),
        ("inmarsat-aero-1200", 1_200),
        ("inmarsat-aero-10500", 10_500),
    ):
        folder = tmp_path / mode
        folder.mkdir()
        (folder / "units.frm").write_bytes(b"".join(units))
        rows = list(listen_aero.parse_output(folder, mode=mode))
        assert len(rows) == len(units)
        assert all(row["aircraft_address"] == "123456" for row in rows)
        assert all(row["frame_hex"] for row in rows)
        assert all(row["bit_rate"] == rate for row in rows)


def test_aero_c_channel_keeps_signalling_and_call_details(tmp_path):
    units = [
        _wire(bytes([0x31]) + bytes(9)),
        _wire(bytes([0x60]) + bytes(9)),
        _wire(bytes([0x01]) + bytes(9)),
    ]
    voice = bytes(range(256)) + bytes(44)
    record = b"".join(units) + voice
    assert len(record) == 336
    (tmp_path / "c.frm").write_bytes(record)
    rows = list(listen_aero.parse_output(tmp_path, mode="inmarsat-aero-8400"))
    assert [row["frame_hex"] for row in rows] == [unit.hex() for unit in units]
    assert all(row["bit_rate"] == 8_400 for row in rows)
    assert all(row["channel_type"] == "C" for row in rows)
    assert all(row["call_details"]["packet_type"] == row["packet_type"] for row in rows)
    assert all(row["call_details"]["signalling"] == row["packet_name"] for row in rows)
    assert all("audio" not in row and "voice" not in row for row in rows)


def test_aero_c_channel_protected_user_data_scrubs_call_details(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    secret_text = "OHMAPROTECTED123"
    payload = _acars_payload(secret_text, label="H1")
    units = _user_data_units(payload)
    _install_helper(
        tmp_path,
        "H1",
        secret_text,
        {"ohma": {"err": 0, "sym_key": [0], "text": "DISCARD"}},
    )
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    rows = list(listen_aero.parse_output(tmp_path, mode="inmarsat-aero-8400"))
    assert len(rows) == len(units)
    secret_hex = secret_text.encode().hex()
    for row in rows:
        assert row["protected"] is True
        assert row["channel_type"] == "C"
        assert row["call_details"]["signalling"] == row["packet_name"]
        assert "data_hex" not in row["call_details"]
        assert not {"frame_hex", "payload_hex", "text"} & row.keys()
        retained = json.dumps(row)
        assert secret_text not in retained and secret_hex not in retained
        projected = listen_fields.clear_headers(row)
        assert "data_hex" not in projected.get("call_details", {})
        assert secret_text not in json.dumps(projected) and secret_hex not in json.dumps(projected)


def test_aero_flight_prefix_requires_a_downlink_block(tmp_path):
    ordinary = _acars_payload("TEST MESSAGE FOR CREW", block="A")
    prefixed = _acars_payload("M01AZZ0001TEST", block="1")
    (tmp_path / "units.frm").write_bytes(
        b"".join(
            _user_data_units(ordinary, q_no=1, ref_no=2)
            + _user_data_units(prefixed, q_no=2, ref_no=3)
        )
    )
    rows = list(listen_aero.parse_output(tmp_path))
    ordinary_final = next(row for row in rows if row.get("block_id") == "A")
    assert ordinary_final["direction"] == "uplink"
    assert ordinary_final["text"] == "TEST MESSAGE FOR CREW"
    assert "flight" not in ordinary_final and "flight_id" not in ordinary_final
    assert not any(party.get("scheme") == "flight" for party in ordinary_final["parties"])
    prefixed_final = next(row for row in rows if row.get("block_id") == "1")
    assert prefixed_final["direction"] == "downlink"
    assert prefixed_final["text"] == "TEST"
    assert prefixed_final["message_number"] == "M01"
    assert prefixed_final["message_number_seq"] == "A"
    assert prefixed_final["flight"] == "ZZ0001"
    assert prefixed_final["flight_id"] == "ZZ0001"
    assert {"role": "sender", "scheme": "flight", "value": "ZZ0001"} in prefixed_final["parties"]


def test_aero_prefixed_downlink_decodes_adsc_cpdlc_and_multiblock(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    adsc_body = "TEST.ADS.TEST01"
    adsc = {
        "err": False,
        "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400, "timestamp": 1234.5}}],
    }
    adsc_envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": adsc,
    }
    _install_helper(tmp_path, "B6", adsc_body, {"arinc622": adsc_envelope}, direction="d")

    single = tmp_path / "single"
    single.mkdir()
    (single / "units.frm").write_bytes(
        b"".join(_user_data_units(_acars_payload(f"M01AZZ0001{adsc_body}", label="B6", block="1")))
    )
    last = list(listen_aero.parse_output(single))[-1]
    assert last["direction"] == "downlink"
    assert last["text"] == adsc_body
    assert last["message_number"] == "M01"
    assert last["message_number_seq"] == "A"
    assert last["flight"] == "ZZ0001"
    assert last["flight_id"] == "ZZ0001"
    assert last["application"] == "adsc"
    assert last["latitude"] == -0.5 and last["longitude"] == 0.25
    assert last["altitude_m"] == pytest.approx(400 * 0.3048)
    assert last["ground_station"] == "TEST"
    assert last["parties"] == [
        {"role": "sender", "scheme": "registration", "value": "TEST1A"},
        {"role": "sender", "scheme": "flight", "value": "ZZ0001"},
        {"role": "receiver", "scheme": "ground-station", "value": "TEST"},
    ]

    # Multi-block prefixed downlink strips the prefix from every block before joining.
    joined = tmp_path / "joined"
    joined.mkdir()
    (joined / "units.frm").write_bytes(
        b"".join(
            _user_data_units(
                _acars_payload("M01AZZ0001TEST.ADS.", label="B6", block="1", more=True),
                q_no=1,
                ref_no=1,
            )
            + _user_data_units(
                _acars_payload("M01BZZ0001TEST01", label="B6", block="2", more=False),
                q_no=1,
                ref_no=2,
            )
        )
    )
    joined_last = list(listen_aero.parse_output(joined))[-1]
    assert joined_last["text"] == adsc_body
    assert joined_last["flight"] == "ZZ0001"
    assert joined_last["application"] == "adsc"
    assert joined_last["latitude"] == -0.5 and joined_last["longitude"] == 0.25

    # Prefixed downlink CPDLC resolves to a request rather than failing application_hint.
    cpdlc_body = "TEST.AT1.TEST01"
    cpdlc = {"err": False, "header": {"msg_id": 2}, "msg_elements": [{"dM0": None}]}
    cpdlc_envelope = {
        "msg_type": "fans1a_cpdlc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "cpdlc": cpdlc,
    }
    _install_helper(tmp_path, "BA", cpdlc_body, {"arinc622": cpdlc_envelope}, direction="d")
    cpdlc_dir = tmp_path / "cpdlc"
    cpdlc_dir.mkdir()
    (cpdlc_dir / "units.frm").write_bytes(
        b"".join(_user_data_units(_acars_payload(f"M02AZZ0001{cpdlc_body}", label="BA", block="1")))
    )
    cpdlc_last = list(listen_aero.parse_output(cpdlc_dir))[-1]
    assert cpdlc_last["text"] == cpdlc_body
    assert cpdlc_last["flight"] == "ZZ0001"
    assert cpdlc_last["application"] == "cpdlc"
    assert cpdlc_last["request"] == cpdlc["msg_elements"]


def test_aero_ground_station_role_follows_message_direction(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "TEST.ADS.TEST01"
    adsc = {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]}
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": adsc,
    }
    _install_helper(tmp_path, "B6", text, {"arinc622": envelope}, direction="d")
    downlink = _user_data_units(_acars_payload(text, block="1"), q_no=1, ref_no=2)
    (tmp_path / "units.frm").write_bytes(b"".join(downlink))
    last = list(listen_aero.parse_output(tmp_path))[-1]
    assert last["direction"] == "downlink"
    assert last["parties"] == [
        {"role": "sender", "scheme": "registration", "value": "TEST1A"},
        {"role": "receiver", "scheme": "ground-station", "value": "TEST"},
    ]
    _install_helper(tmp_path, "B6", text, {"arinc622": envelope}, direction="u")
    uplink = _user_data_units(_acars_payload(text, block="A"), q_no=1, ref_no=2)
    (tmp_path / "units.frm").write_bytes(b"".join(uplink))
    last = list(listen_aero.parse_output(tmp_path))[-1]
    assert last["direction"] == "uplink"
    assert last["parties"] == [
        {"role": "receiver", "scheme": "registration", "value": "TEST1A"},
        {"role": "sender", "scheme": "ground-station", "value": "TEST"},
    ]


def test_aero_c_channel_skips_a_bad_checksum(tmp_path):
    good = [
        _wire(bytes([0x31]) + bytes(9)),
        _wire(bytes([0x60]) + bytes(9)),
        _wire(bytes([0x01]) + bytes(9)),
    ]
    bad = b"!" + good[1][1:]
    record = good[0] + bad + good[2] + bytes(300)
    (tmp_path / "c.frm").write_bytes(record)
    rows = list(listen_aero.parse_output(tmp_path, mode="inmarsat-aero-8400"))
    assert [row["frame_hex"] for row in rows] == [good[0].hex(), good[2].hex()]


def test_aero_c_channel_truncated_final_record_keeps_signalling_prefix():
    first_units = [
        _wire(bytes([0x31]) + bytes(9)),
        _wire(bytes([0x60]) + bytes(9)),
        _wire(bytes([0x01]) + bytes(9)),
    ]
    trailing_units = [
        _wire(bytes([0x31]) + bytes(8) + b"\x02"),
        _wire(bytes([0x60]) + bytes(8) + b"\x03"),
        _wire(bytes([0x01]) + bytes(8) + b"\x04"),
    ]
    record = b"".join(first_units) + bytes(300)
    assert len(record) == 336
    data = record + b"".join(trailing_units)
    assert len(data) == 336 + 36
    assert (
        list(listen_aero.iter_units(BytesIO(data), bit_rate=8_400)) == first_units + trailing_units
    )
    # Voice octets after the 36-byte signalling prefix are never scanned, even
    # when they happen to pass the unit CRC.
    voice_unit = _wire(bytes([0x32]) + bytes(9))
    truncated_voice = record + b"".join(trailing_units) + voice_unit
    assert list(listen_aero.iter_units(BytesIO(truncated_voice), bit_rate=8_400)) == (
        first_units + trailing_units
    )


def test_aero_c_channel_bad_initial_checksum_keeps_record_framing(tmp_path):
    good = [
        _wire(bytes([0x31]) + bytes(9)),
        _wire(bytes([0x60]) + bytes(9)),
        _wire(bytes([0x01]) + bytes(9)),
    ]
    bad = b"!" + good[1][1:]
    voice_unit = _wire(bytes([0x32]) + bytes(9))
    record = good[0] + bad + good[2] + voice_unit + bytes(288)
    assert len(record) == 336
    (tmp_path / "c.frm").write_bytes(record)
    rows = list(listen_aero.parse_output(tmp_path, mode="inmarsat-aero-8400"))
    assert [row["frame_hex"] for row in rows] == [good[0].hex(), good[2].hex()]
    assert all(row["call_details"]["packet_type"] == row["packet_type"] for row in rows)


def test_aero_missing_final_acars_block_is_marked_incomplete(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    units = _user_data_units(_acars_payload("INVENTED FIRST PART", block="A", more=True))
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    rows = list(listen_aero.parse_output(tmp_path))
    assert len(rows) == len(units)
    finals = [row for row in rows if "block_id" in row]
    assert finals and all(row["incomplete"] is True for row in finals)
    assert all(row["payload_state"] == "incomplete" for row in finals)


def test_aero_ads_c_time_and_cpdlc_clearance(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "TEST.ADS.TEST01"
    units = _user_data_units(_acars_payload(text))
    (tmp_path / "units.frm").write_bytes(b"".join(units))
    adsc = {
        "err": False,
        "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400, "timestamp": 1234.5}}],
    }
    envelope = {
        "msg_type": "adsc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "adsc": adsc,
    }
    _install_helper(tmp_path, "B6", text, {"arinc622": envelope})
    rows = list(listen_aero.parse_output(tmp_path))
    last = rows[-1]
    assert last["time"] == 1234.5 and last["timestamp"] == 1234.5
    assert last["ground_station"] == "TEST"

    cpdlc_text = "TEST.AT1.TEST01"
    cpdlc_units = _user_data_units(_acars_payload(cpdlc_text, label="BA"))
    (tmp_path / "units.frm").write_bytes(b"".join(cpdlc_units))
    cpdlc = {"err": False, "header": {"msg_id": 2}, "msg_elements": [{"dM0": None}]}
    cpdlc_envelope = {
        "msg_type": "fans1a_cpdlc_msg",
        "crc_ok": True,
        "gs_addr": "TEST",
        "air_addr": "TEST1A",
        "cpdlc": cpdlc,
    }
    _install_helper(tmp_path, "BA", cpdlc_text, {"arinc622": cpdlc_envelope})
    cpdlc_rows = list(listen_aero.parse_output(tmp_path))
    assert cpdlc_rows[-1]["application"] == "cpdlc"
    assert cpdlc_rows[-1]["clearance"] == cpdlc["msg_elements"]
    assert cpdlc_rows[-1]["cpdlc_message"] == cpdlc["msg_elements"]


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
@pytest.mark.parametrize(
    ("mode", "pipeline", "rate"),
    [
        ("inmarsat-aero-600", "inmarsat_aero_6", 600),
        ("inmarsat-aero-1200", "inmarsat_aero_12", 1_200),
        ("inmarsat-aero-10500", "inmarsat_aero_105", 10_500),
        ("inmarsat-aero-8400", "inmarsat_aero_84", 8_400),
    ],
)
def test_aero_cli_uses_the_pipeline_for_each_rate(tmp_path, monkeypatch, mode, pipeline, rate):
    monkeypatch.setenv("PATH", str(tmp_path))
    if rate == 8_400:
        units = [
            _wire(bytes([0x31]) + bytes(9)),
            _wire(bytes([0x60]) + bytes(9)),
            _wire(bytes([0x01]) + bytes(9)),
        ]
        content = b"".join(units) + bytes(300)
    else:
        units = [FIRST, SECOND]
        content = b"".join(units)
    _tool(
        tmp_path,
        "satframe",
        f"""import sys
from pathlib import Path
assert sys.argv[1:] == [{pipeline!r}]
assert Path('in.f32').stat().st_size > 0
Path('frame.frm').write_bytes({content!r})
""",
    )
    monkeypatch.delenv("AIRSWEEPER_DMR_KEYRING", raising=False)
    write_scene(tmp_path / "recordings", "invented", _wave(), HZ, 50_000)
    db = tmp_path / "result.db"
    assert (
        cli.main(
            [
                "listen",
                "1500",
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
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT protocol,passed,check_kind,fields FROM messages ORDER BY id"
        ).fetchall()
    assert len(rows) == len(units)
    assert all(
        (protocol, passed, check) == (mode, 1, "Aero signal unit CRC-16")
        for protocol, passed, check, _ in rows
    )
    decoded = [json.loads(fields)["decoded"] for _, _, _, fields in rows]
    assert [row["frame_hex"] for row in decoded] == [unit.hex() for unit in units]
    assert all(row["bit_rate"] == rate for row in decoded)
    if rate == 8_400:
        assert all(row["channel_type"] == "C" and row["call_details"] for row in decoded)

"""MPT 1327 control and traffic, using independent synthetic check bits."""

import numpy as np

from airsweeper import listen_fields as fields
from airsweeper.synth import trunking


def test_control_and_traffic():
    rng = np.random.default_rng(5)
    frames = list(fields.narrow(trunking.make_mpt1327(rng, 2), 48000, "mpt"))
    assert len(frames) >= 16
    assert all(
        row["message"] == "ALH" and row["channel_low"] == 5 and row["wait"] == 2
        for _, _, row in frames
    )
    assert sum(row.get("control_system") == 0x1ABC for _, _, row in frames) >= 15
    traffic = list(fields.narrow(trunking.mpt_traffic(rng, False), 48000, "mpt"))
    assert len(traffic) == 5
    assert all(row["variant"] == "traffic" and "system" not in row for _, _, row in traffic)
    assert not list(fields.narrow(trunking.mpt_traffic(rng, True), 48000, "mpt"))


def test_ack_and_damaged_word():
    data = (
        (1 << 47)
        | (3 << 40)
        | (5 << 27)
        | (1 << 26)
        | (1 << 21)
        | (2 << 18)
        | (6 << 5)
        | (1 << 4)
        | 7
    )
    word = data << 16 | trunking.mpt_checks(data)
    row = fields.mpt_word(word, False)
    assert row and row["message"] == "ACKQ" and row["qualifier"] == 1
    assert (row["prefix"], row["ident1"], row["ident2"], row["n"]) == (3, 5, 6, 7)
    assert fields.mpt_word(word ^ 1, False) is None


def test_dispatch_keeps_measurements_separate(monkeypatch):
    from types import SimpleNamespace

    from airsweeper import listen_readers

    iq = np.zeros(1, dtype="c8")

    def events(*args):
        yield 0, None, {"certainty": "measured"}
        yield 1, "CRC", {"encrypted": True}
        yield 2, "CRC", {"protected": True}
        yield 3, "CRC", {"type": "example"}

    module = SimpleNamespace(NAME="sample", read=events)
    monkeypatch.setattr(fields, "reader", lambda mode: module)
    monkeypatch.setitem(fields.MEASUREMENT_READERS, "sample", "sample")
    assert list(fields.packets(iq, 48000, "sample")) == [
        (0, None, {"certainty": "measured"}),
        (1, "CRC", {"encrypted": True}),
        (2, "CRC", {"protected": True}),
        (3, "CRC", {"type": "example"}),
    ]
    assert list(fields.packets(iq, 48000, "checked")) == [
        (1, "CRC", {"encrypted": True}),
        (2, "CRC", {"protected": True}),
        (3, "CRC", {"type": "example"}),
    ]
    assert not set(listen_readers.NARROW_MODES).intersection(fields.MEASUREMENT_READERS)


def test_optional_measurement_registry(monkeypatch):
    import runpy

    from airsweeper import listen_readers

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    registry = runpy.run_path(listen_readers.__file__)
    measured = registry["MEASUREMENT_READERS"]
    for mode in ("repeated-ppm", "fsk-30000", "fsk-2504", "polled-20000"):
        assert measured[mode] == "listen_pulses"
    assert measured["eurochron"] == "listen_sensors"
    assert registry["PACKET_READERS"]["cc-50000"] == "listen_srd"
    assert "cc-50000" not in measured
    assert not set(registry["NARROW_MODES"]).intersection(measured)


def _address(category, body, parameters=0):
    data = (1 << 47) | (parameters << 27) | (1 << 26) | (category << 23) | body
    return data << 16 | trunking.mpt_checks(data)


def _broadcast(sysdef, arguments):
    return _address(0, (3 << 21) | (4 << 18) | arguments, (sysdef << 15) | 123)


def _read_words(words):
    from airsweeper.synth.base import fm

    bits = np.concatenate([trunking.bits_of(word, 64) for word in words])
    tones = np.repeat(np.where(bits, 1200.0, 1800.0), 40)
    iq = fm(1500 * np.sin(2 * np.pi * np.cumsum(tones) / 48000), 48000)
    return [r for _, _, r in fields.narrow(iq, 48000, "mpt")]


def test_broadcasts_through_checked_control_channel():
    # Distinguish the transmitting system from the advertised one. Drop the damaged copy.
    reg = _broadcast(3, (3 << 12) | (1 << 11))
    maintenance_word = _broadcast(2, (12 << 12) | (1 << 11) | 9)
    c = trunking.mpt_system_word(41)
    rows = _read_words([c, maintenance_word, c, reg ^ 1, c, reg])
    assert [r["sysdef"] for r in rows] == [2, 3]
    assert all(r["message"] == "BCAST" and r["broadcast_system"] == 123 for r in rows)
    assert rows[1]["control_system"] == 41 and rows[1]["system_word"] == "CCSC"
    maintenance, registration = rows
    assert maintenance["broadcast"] == "call maintenance"
    assert maintenance["maintenance_interval_s"] == 12
    assert not maintenance["pressel_on_required"]
    assert not maintenance["individual_maintenance_address"]
    assert maintenance["mpt1343"]["call_limit_s"] == 780
    assert registration["broadcast"] == "registration"
    assert registration["mpt1343"]["registration_records"] == 3
    assert registration["mpt1343"]["registration_mode"] == "temporary"


def test_broadcast_boundaries_and_unknown_services():
    for code, seconds in [(1, 300), (10, 10), (254, 254)]:
        row = fields.mpt_word(_broadcast(2, code), False)
        assert row and row["mpt1343"]["call_limit_s"] == seconds
    for code, limit in [(0, "configured"), (255, "unlimited")]:
        row = fields.mpt_word(_broadcast(2, (1 << 17) | (1 << 10) | code), False)
        assert row and row["mpt1343"]["call_limit"] == limit
        assert "maintenance_interval_s" not in row and not row["periodic_maintenance"]
        assert row["pressel_on_required"] and row["individual_maintenance_address"]
    row = fields.mpt_word(_broadcast(3, 0), False)
    assert row and row["mpt1343"]["registration_records"] is None
    assert row["mpt1343"]["registration_mode"] == "normal"
    for code, name in (
        (0, "announce control channel"),
        (1, "withdraw control channel"),
        (4, "adjacent control channel"),
        (5, "vote now"),
    ):
        row = fields.mpt_word(_broadcast(code, (321 << 8) | 128 | 3), False)
        assert row and row["broadcast"] == name and row["control_channel"] == 321
        assert ("adjacent_site" in row) == (code >= 4)
        assert ("mpt1343" in row) == (code != 1)
        if code >= 4:
            assert row["adjacent_site"] == 3
        if code != 1:
            assert row["mpt1343"]["time_sharing_possible"]
    for code, name in [(6, "reserved"), (15, "reserved"), (16, "custom"), (31, "custom")]:
        row = fields.mpt_word(_broadcast(code, 789), False)
        assert row and row["arguments"] == 789 and row["broadcast"] == name
        assert "control_channel" not in row and "mpt1343" not in row


def test_frame_markers_and_miscellaneous_commands():
    for n, length in [(0, 0), (11, 12), (15, 32)]:
        row = fields.mpt_word(_address(0, (6 << 11) | n), False)
        assert row and row["frame_slots"] == length and row["wait_slots"] == 10
        assert row["invitation"] == "any single word"
    for n, length in enumerate((0, 1, 3, 6)):
        data = (1 << 47) | n
        gtc = fields.mpt_word(data << 16 | trunking.mpt_checks(data), False)
        assert gtc and gtc["type"] == "GTC" and gtc["frame_slots"] == length
    maint = fields.mpt_word(_address(0, (25 << 18) | (33 << 8) | (2 << 5)), True)
    assert maint and maint["operation"] == "periodic" and maint["channel"] == 33
    clear = fields.mpt_word(_address(0, (26 << 18) | 0xAAA, (46 << 10) | 17), True)
    assert clear and clear["channel"] == 46 and clear["control_channel"] == 17
    move = fields.mpt_word(_address(0, (27 << 18) | (21 << 8) | (5 << 3)), False)
    assert move and move["control_channel"] == 21 and move["qualifier_bits"] == 5


def test_standard_data_names_preserve_direction_uncertainty():
    head = fields.mpt_word(_address(1, (1 << 22) | (2 << 20) | (5 << 13) | 11), False)
    assert head and head["message"] == "HEAD" and head["data_words"] == 3
    assert (head["prefix2"], head["ident2"]) == (5, 11)
    for kind, inbound in [(0, "SAMIS"), (1, "SAMIU")]:
        row = fields.mpt_word(_address(1, kind << 21), False)
        assert row and row["outbound_message"] == "SAMO" and row["inbound_message"] == inbound
    for kind, outbound, inbound in [(0, "GTT", "DRUGI"), (1, "AHYD", "RQD")]:
        row = fields.mpt_word(_address(2, kind << 22), False)
        assert row and row["outbound_message"] == outbound and row["inbound_message"] == inbound
        assert "channel" not in row and "message" not in row
    for job, name in enumerate(
        (
            "DACK+DAL",
            "DACK+DALG",
            "DACK+DALN",
            "DACK+GO",
            "DACKZ",
            "DACKD",
            "reserved",
            "spare",
            "DAHY",
            "reserved",
            "DRQG",
            "reserved",
            None,
            "reserved",
            None,
            "RLA",
        )
    ):
        row = fields.mpt_word(_address(5, job << 18), True)
        assert row and row["job"] == job and row.get("message") == name
        if name is None:
            assert (row["outbound_message"], row["inbound_message"]) == (
                ("DAHYZ", "DRQZ") if job == 12 else ("DAHYX", "DRQX")
            )
    for task, name in enumerate(("SACK", "SITH")):
        row = fields.mpt_word(_address(5, (1 << 22) | (task << 21) | 7), True)
        assert row and row["message"] == name and row["task"] == task
    for cat in (3, 4, 6, 7):
        row = fields.mpt_word(_address(cat, 131), False)
        assert row and row["message"] == ("spare" if cat < 5 else "reserved")
        assert row["arguments"] == 131


def test_direction_needs_a_checked_system_word():
    data = trunking.mpt_system_word(81, data_channel=True)
    control = trunking.mpt_system_word(30)
    system = fields.mpt_word(data, True)
    assert system and system["message"] == "DCSC" and system["system"] == 81
    control_word = fields.mpt_word(control, False)
    assert control_word and control_word["message"] == "CCSC"
    grant = _address(2, (71 << 12) | 37)
    # Keep the sync intact while damaging a system bit in the middle pair.
    rows = _read_words([control, grant, control ^ (1 << 50), grant, data, grant])
    assert len(rows) == 3
    assert rows[0]["message"] == "GTT" and rows[0]["outbound_channel"] == 71
    assert rows[0]["transaction"] == 37
    assert "message" not in rows[1] and "control_system" not in rows[1]
    assert rows[2]["system_word"] == "DCSC" and rows[2]["data_system"] == 81
    assert rows[2]["message"] == "GTT" and "control_system" not in rows[2]


def test_data_fragment_lengths_and_transactions():
    for group, words, offset in [(0, 42, 7), (1, 189, 5)]:
        body = (3 << 21) | (group << 20) | (1 << 19) | (39 << 13) | (words << offset) | 1
        row = fields.mpt_word(_address(5, body, 13 << 10), True)
        assert row and row["message"] == "SITH" and row["fragment_words"] == words
        assert row["transaction"] == 13 and row["last_bit"] == 39 and row["more"]
    ack = fields.mpt_word(
        _address(5, (3 << 18) | (1 << 14) | (13 << 7) | (24 << 1), (7 << 10) | 9), True
    )
    assert ack and ack["message"] == "DACK+GO" and ack["positive"]
    assert (ack["ack_transaction"], ack["reply_transaction"]) == (7, 9)
    assert (ack["next_receive_words"], ack["next_transmit_words"]) == (13, 24)


def _mpt_info(info):
    return info << 16 | trunking.mpt_checks(info)


def _head_words(text, words, gfi):
    total = 41 + 46 * (words - 1)
    value = 0
    if gfi == 3:
        for char in text:
            value = value << 7 | ord(char)
        value <<= total - 7 * len(text)
    else:
        count = total // 4
        digits = ["0123456789 *#".index(char) for char in text]
        digits += [10] * (count - len(digits))
        for digit in digits:
            value = value << 4 | digit
        value <<= total - 4 * count
    first = (1 << 46) | (gfi << 43) | (1 << 42) | (value >> (total - 41))
    result = [first]
    for index in range(1, words):
        shift = total - 41 - 46 * index
        result.append((value >> shift) & ((1 << 46) - 1))
    return result


def test_head_one_to_four_words_ascii_bcd_and_data_hex():
    control = trunking.mpt_system_word(41)
    for words in (1, 2, 3, 4):
        for gfi, text in ((3, "DEMO MESSAGE"), (1, "12345")):
            total = 41 + 46 * (words - 1)
            capacity = total // 7 if gfi == 3 else total // 4
            if len(text) > capacity:
                continue
            head = _address(1, (1 << 22) | ((words - 1) << 20) | (4 << 13) | 23, (3 << 13) | 21)
            payload = [_mpt_info(word) for word in _head_words(text, words, gfi)]
            rows = _read_words([control, head, *payload])
            decoded = [row for row in rows if row.get("message") == "HEAD"]
            assert len(decoded) == 1
            row = decoded[0]
            assert row["text"] == text and row["assembled_words"] == words
            assert row["encoding"] == ("mpt1343-ascii" if gfi == 3 else "mpt1343-bcd")
            assert len(row["data_hex"]) == 12 * words
            assert all("data_hex" in item for item in rows if item["type"] == "data")


def test_sith_text_data_hex_and_marker():
    control = trunking.mpt_system_word(41, data_channel=True)
    header = _mpt_info(
        (1 << 47) | (23 << 37) | (1 << 26) | (5 << 23) | (3 << 21) | (13 << 13) | (2 << 7)
    )
    text_bits = 0
    for char in "HI":
        text_bits = text_bits << 7 | ord(char)
    value = text_bits << (87 - 14)
    first = (1 << 46) | (3 << 43) | (1 << 42) | (value >> 46)
    second = (value & ((1 << 46) - 1)) | (1 << 34)
    rows = _read_words([control, header, _mpt_info(first), _mpt_info(second)])
    sith = [row for row in rows if row.get("message") == "SITH"]
    assert len(sith) == 1
    assert sith[0]["text"] == "HI" and sith[0]["encoding"] == "mpt1343-ascii"
    assert sith[0]["assembled_words"] == 2
    assert sith[0]["data_hex"] == "5d2248000000000400000000"


def test_mpt_text_and_frame_hex_persist_to_store(tmp_path):
    import json

    from airsweeper import listen_store

    control = trunking.mpt_system_word(41)
    head = _address(1, (1 << 22) | (4 << 13) | 23, (3 << 13) | 21)
    payload = [_mpt_info(word) for word in _head_words("DEMO", 2, 3)]
    rows = [
        {
            "utc": "2026-01-01T00:00:00.000000Z",
            "frequency_hz": 440_000_000,
            "mode": "mpt",
            "sample_offset": index,
            "decoder": "mpt",
            "decoder_version": "8",
            "passed": True,
            "check": "MPT BCH and parity",
            "decoded": row,
        }
        for index, row in enumerate(_read_words([control, head, *payload]))
    ]
    with listen_store.run(tmp_path / "mpt.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", row) for row in rows], {"path": "x"})
        saved = [
            json.loads(item)["decoded"] for (item,) in db.execute("SELECT fields FROM messages")
        ]
    text = [row for row in saved if row.get("text") == "DEMO"]
    assert text and text[0]["frame_hex"] and text[0]["data_hex"]

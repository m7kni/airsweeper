"""DMR data from synthetic transmissions through the private channel and store."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli, listen_dmr
from airsweeper.synth import fourfsk, trunking
from airsweeper.synth.scene import mix, write_scene


def test_control_across_chunks_and_rejection():
    rng = np.random.default_rng(1)
    iq = trunking.make_dmr_tier3(rng, 6)
    noise = mix([], 0, 48000, 6, rng, noise_rms=0.06)

    def read(offset):
        return listen_dmr.read(
            iq * np.exp(2j * np.pi * offset * np.arange(iq.size) / 48000) + noise, 48000
        )

    rows, counts = read(120)
    assert counts == (99, 0)
    assert len(rows) == 99
    assert {fields["opcode"] for _, _, fields in rows} == {25, 40}
    assert all(fields["slot"] == 1 and fields["colour"] == 5 for _, _, fields in rows)
    assert np.allclose(np.diff([t for t, _, _ in rows]), 0.06, atol=0.0002)
    assert read(17600) == ([], (0, 0))
    assert listen_dmr.read(noise, 48000) == ([], (0, 0))
    assert listen_dmr.read(noise[:90], 48000) == ([], (0, 0))


def test_a_weak_signal_is_read_through_the_filter_of_the_standard():
    rng = np.random.default_rng(1)
    iq = trunking.make_dmr_tier3(rng, 6)
    weak = iq + mix([], 0, 48000, 6, rng, noise_rms=0.6)
    rows, (passed, failed) = listen_dmr.read(weak, 48000)
    # A plain average over the symbol reads 65 of these 99 messages.
    assert passed >= 95 and not failed
    sent = {(f["opcode"], f["frame_hex"]) for _, _, f in listen_dmr.read(iq, 48000)[0]}
    assert {(f["opcode"], f["frame_hex"]) for _, _, f in rows} <= sent


def test_cli_control_saved_once(tmp_path):
    x = trunking.make_dmr_tier3(np.random.default_rng(1), 1)
    write_scene(tmp_path / "recordings", "dmr", x, 440000000, 48000)
    out = tmp_path / "saved"
    db = out / "listen.db"
    args = [
        "listen",
        "440",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
        "--mode",
        "dmr-data",
    ]
    assert cli.main(args) != 0
    assert not db.exists()
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "select fields from messages where passed=1 and protocol='dmr' order by utc"
        ).fetchall()
    assert len(rows) == len(listen_dmr.read(x, 48000)[0]) >= 15
    data = json.loads(rows[0][0])
    assert data["decoder"] == "dmr-data" and data["decoder_version"] >= 1
    assert data["sample_offset"] > 0
    assert data["decoded"]["system"] == trunking.SYSTEM
    assert not list(out.glob("*.mp3"))


@pytest.mark.parametrize(("rate", "count"), [(48000, 33009), (50000, 34384)])
def test_packet_with_a_short_final_sync_block(rate, count):
    from airsweeper.synth.dmr_data import packet
    from airsweeper.synth.scene import resample

    # Five final search positions give a contiguous but read-only window.
    rng = np.random.default_rng(23)
    tx = resample(packet(rng, confirmed=True), 48000, rate)
    iq = mix([], 0, rate, count / rate, rng, noise_rms=0.003)
    iq[-len(tx) :] += tx
    rows, counts = listen_dmr.read(np.repeat(iq, 2)[::2], rate)
    [(delay, _, fields)] = rows
    assert counts == (1, 0)
    assert delay == pytest.approx((count - len(tx)) / rate + 0.07375, abs=2 / rate)
    assert fields["message_check"] == "CRC-32"


def test_packet_checks_at_each_rate():
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(12)
    for kind, rate in ((7, "1/2"), (8, "3/4"), (10, "1")):
        for confirmed in (False, True):
            for damage in ["", "message", "block"] if confirmed else ["", "message"]:
                iq = packet(rng, kind, confirmed=confirmed, damage=damage)
                rows, _ = listen_dmr.read(iq, 48000)
                [(_, _, fields)] = rows
                assert fields["source"] == 1 and fields["destination"] == 2
                if damage:
                    assert "text" not in fields and "blocks_hex" not in fields
                else:
                    assert fields["text"] == "synthetic message"
                    assert fields["data_rate"] == rate
                    assert fields["message_check"] == "CRC-32"
                    assert len(fields["blocks_hex"]) == fields["blocks"]
                    assert fields["parties"] == [
                        {"scheme": "dmr-radio", "role": "sender", "value": "1"},
                        {"scheme": "dmr-radio", "role": "receiver", "value": "2"},
                    ]


def test_udt_location_and_privacy():
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(2)
    for protected in (True, False):
        rows, _ = listen_dmr.read(packet(rng, udt=True, protected=protected), 48000)
        [(_, _, fields)] = rows
        if protected:
            assert fields["protected"] and "latitude" not in fields and "blocks_hex" not in fields
        else:
            assert fields["fix_time"] == "07:08:10"
            assert np.isclose(fields["latitude"], 1 + 2.0003 / 60)
            assert np.isclose(fields["longitude"], -4 - 5.0006 / 60)
            assert fields["speed_kmh"] == 4 * 1.852


def test_cli_stores_checked_packet_and_position(tmp_path):
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(3)
    iq = np.concatenate(
        [
            packet(rng, 8, confirmed=True),
            packet(rng, udt=True),
            packet(rng, udt=True, protected=True),
        ]
    )
    write_scene(tmp_path / "recordings", "packets", iq, 440000000, 48000)
    db = tmp_path / "out" / "listen.db"
    for _ in range(2):
        assert (
            cli.main(
                [
                    "listen",
                    "440",
                    "--data",
                    str(tmp_path),
                    "--out",
                    str(db.parent),
                    "--database",
                    str(db),
                    "--mode",
                    "dmr-data",
                    "--save-data",
                ]
            )
            == 0
        )
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "select text,length(raw) from messages where text is not null"
        ).fetchall() == [("synthetic message", 12)]
        [(fmt, latitude, longitude)] = conn.execute(
            "select format,latitude,longitude from positions"
        )
        assert (
            fmt == "dmr-udt"
            and np.isclose(latitude, 1 + 2.0003 / 60)
            and np.isclose(longitude, -4 - 5.0006 / 60)
        )
        assert not conn.execute("pragma foreign_key_check").fetchall()


def test_alias_and_embedded_position_survive_voice_privacy_and_need_checks():
    from airsweeper.synth.dmr_data import signalling_call

    for private, broken in ((False, False), (True, False), (False, True)):
        x = signalling_call(np.random.default_rng(5), private=private, broken=broken)
        rows, _ = listen_dmr.read(x, 48000)
        assert rows[0][2]["type"] == "voice link header"
        if private:
            assert [fields["type"] for _, _, fields in rows] == [
                "voice link header",
                "talker alias",
                "embedded GPS",
            ]
            assert "frame_hex" not in rows[0][2]
            assert rows[1][2]["text"] == "samplecall"
            assert not rows[1][2]["protected"] and not rows[2][2]["protected"]
            continue
        assert [v["text"] for _, _, v in rows if "text" in v] == ([] if broken else ["samplecall"])
        fix = rows[-1][2]
        assert fix["type"] == "embedded GPS" and fix["latitude"] == -45 and fix["longitude"] == 90
        assert fix["source"] == rows[0][2]["source"] and fix["slot"] == 1


def test_control_services():
    from airsweeper.synth.dmr_data import signalling

    air = signalling(
        np.random.default_rng(1),
        [
            (3, bytes([159, 0, 2, 14, 0, 0, 3, 0, 0, 2])),
            (3, bytes([156, 0, 0, 0, 0, 0, 1, 0, 0, 2])),
            (3, bytes([159, 16, 0, 0, 0, 0, 3, 0, 0, 4])),
            (3, bytes([190, 16, 193, 128, 8, 0, 0, 0, 0, 0])),
            (3, bytes([131, 6, 0, 0, 4, 0, 0, 5, 40, 2])),
            (3, bytes([223, 16, 0, 0, 0, 0, 3, 0, 0, 4])),
            (6, bytes([14, 160, 0, 0, 3, 0, 0, 4, 1, 2])),
            (11, bytes(10)),
        ],
    )
    fields = [d for _, _, d in listen_dmr.read(air, 48000)[0]]
    registration, radio, alert, site, grant, protected, status, lip = fields
    assert registration["register"] and registration["source"] == 2
    assert radio["service"] == "radio check" and radio["destination"] == 1
    assert alert["service"] == "call alert" and alert["source"] == 4
    assert site["activity"] == [{"logical_slot": 1, "destination": 8, "group": True}]
    assert (
        grant["variant"] == "Connect Plus"
        and grant["grant_slot"] == 2
        and grant["destination"] == 5
    )
    assert not protected["protected"]
    assert (protected["source"], protected["destination"]) == (4, 3)
    assert bytes.fromhex(protected["frame_hex"])[:10] == bytes([223, 16, 0, 0, 0, 0, 3, 0, 0, 4])
    assert status["status"] == 258 and lip["position_format"] == "dmr-lip"


def test_clear_udp_applications():
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(6)
    for service, key, expected in (
        ((5016, "trial".encode("utf-16-be"), True), "text", "trial"),
        ((4007, b"0005" + "trial".encode("utf-16-le"), False), "text", "trial"),
        ((4005, bytes([0, 1, 4]), False), "action", "presence query"),
        ((4001, bytes([7, 9, 81, 0, 0, 0, 0, 0, 0, 0, 0]), False), "position_format", "dmr-lrrp"),
    ):
        rows, _ = listen_dmr.read(packet(rng, 7, confirmed=True, service=service), 48000)
        [(_, _, fields)] = rows
        assert fields[key] == expected and fields["destination_port"] == service[0]
        assert fields["message_check"] == "CRC-32" and fields["block_check"] == "CRC-9 and serial"
        rows, _ = listen_dmr.read(
            packet(rng, 7, confirmed=True, service=service, damage="message"), 48000
        )
        assert key not in rows[0][2] and "blocks_hex" not in rows[0][2]


def test_trunked_channel_definition_and_site_state():
    from airsweeper.synth.dmr_data import signalling

    definition = (7 << 46 | 123 << 36 | 40 << 23 | 124 << 13 | 56).to_bytes(8)
    air = signalling(
        np.random.default_rng(3),
        [
            (4, bytes([49, 0, 255, 240, 0, 0, 3, 0, 0, 4])),
            (5, bytes([177, 2]) + definition),
            (3, bytes([74, 104, 17, 35, 0, 1, 2, 3, 4, 5])),
            (3, bytes([11, 104, 8, 32, 0, 0, 0, 0, 0, 0])),
        ],
    )
    grant, state, adjacent = [d for _, _, d in listen_dmr.read(air, 48000)[0]]
    assert (
        grant["tx_hz"] == 123005000
        and grant["rx_hz"] == 124007000
        and grant["absolute_channel"] == 7
    )
    assert state["variant"] == "Hytera XPT" and state["states"] == [1, 2, 3]
    assert state["sequence"] == 1 and not state["parties"]
    assert adjacent["neighbours"] == [{"site": 1, "free_repeater": 2}]


def _voice_call(call, rows, tx, privacy=(), decoded=()):
    calls = decoded or [call]
    return listen_dmr.voice_calls(calls, rows, tx, privacy)[calls.index(call)]


def test_call_identity_stays_with_its_slot_and_transmission():
    from dataclasses import replace

    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth.dmr_data import signalling_call

    rows, _ = listen_dmr.read(signalling_call(np.random.default_rng(5)), 48000)
    t, check, link = rows[0]
    other = (t, check, dict(link, source=2, slot=2, protected=True))
    later = (t + 2, check, dict(link, source=3, protected=True))
    tx = Transmission(0, 48000, 0, "dmr")
    call = Call(None, 0, 1, slot=1)
    matched, fields = _voice_call(call, [*rows, other, later], tx)
    assert not matched.encrypted and matched.source == str(link["source"])
    assert fields["group"] and fields["colour"] == link["colour"]
    assert _voice_call(replace(call, slot=2), [*rows, other], tx)[0].encrypted
    ambiguous, fields = _voice_call(call, [*rows, (t, check, dict(link, source=3))], tx)
    assert ambiguous == call and fields["group"] is None
    assert _voice_call(replace(call, slot=None), rows, tx)[0].slot is None


def test_repeated_link_without_slot_does_not_hide_checked_group():
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth import fourfsk

    iq = fourfsk.make_dmr_base(np.random.default_rng(2), 4)
    rows, _ = listen_dmr.read(iq, 48000)
    assert {link["slot"] for _, _, link in rows} == {1, None}
    tx = Transmission(0, len(iq), 0, "dmr")
    call = Call(None, 0, 4, 1, str(fourfsk.TALKGROUP), str(fourfsk.SOURCE), "CC 05")
    assert _voice_call(call, rows, tx)[1]["group"] is True
    protected = [(t, check, dict(link, protected=True)) for t, check, link in rows]
    separate = listen_dmr.voice_calls([], protected, tx)
    assert len(separate) == len(protected)
    assert {event.slot for event, _ in separate} == {1, None}
    assert all(event.source == call.source and fields["group"] for event, fields in separate)
    assert len(listen_dmr.voice_calls([call], protected, tx)) == 1


@pytest.fixture
def protected_header():
    from airsweeper.synth.dmr_data import signalling_call

    iq = signalling_call(np.random.default_rng(5), private=True)
    _, check, link = listen_dmr.read(iq, 48000)[0][0]
    return check, link


def test_repeated_protected_headers_stop_at_transmission_end(protected_header):
    from airsweeper.listen.sync import Transmission

    check, link = protected_header
    rows = [(t, check, link) for t in (0.2, 0.08, 0.14, 0.26)]
    [(event, fields)] = listen_dmr.voice_calls([], rows, Transmission(0, 10080, 0, "dmr"))
    assert event.sample == 3840 and event.seconds == pytest.approx(0.13)
    assert event.encrypted and event.wav is None and fields["parties"] == link["parties"]
    [(later, _)] = listen_dmr.voice_calls([], rows, Transmission(10080, 48000, 10080, "dmr"))
    assert later.sample == 12480 and later.seconds == 0.0275


@pytest.mark.parametrize(
    "change",
    [
        {"slot": None},
        {"colour": None},
        {"source": 0},
        {"destination": 0},
        {"group": None},
        {"type": "voice link terminator"},
        {"kind": "voice", "slot_type": None},
    ],
)
def test_repeated_protected_non_headers_or_incomplete_identity_stay_separate(
    protected_header, change
):
    from airsweeper.listen.sync import Transmission

    check, link = protected_header
    rows = [(t, check, dict(link, **change)) for t in (0.1, 0.16)]
    parts = listen_dmr.voice_calls([], rows, Transmission(0, 48000, 0, "dmr"))
    assert [call.sample for call, _ in parts] == [4800, 7680]


@pytest.mark.parametrize(
    "change",
    [
        {"protected": False},
        {"type": "voice link terminator"},
        {"type": "privacy header"},
        {"source": 2},
        {"destination": 2},
        {"slot": 2},
        {"colour": 2},
        {"group": False},
    ],
)
def test_repeated_protected_headers_do_not_bridge_other_links(protected_header, change):
    from airsweeper.listen.sync import Transmission

    check, link = protected_header
    rows = [(0.1, check, link), (0.22, check, link), (0.16, check, dict(link, **change))]
    parts = listen_dmr.voice_calls([], rows, Transmission(0, 48000, 0, "dmr"))
    assert sorted(call.sample for call, _ in parts) == (
        [4800, 7680, 10560] if "protected" not in change else [4800, 10560]
    )
    assert all(call.seconds == 0.0275 for call, _ in parts)


@pytest.mark.parametrize("encrypted", [False, None])
def test_repeated_protected_headers_do_not_bridge_audio_or_one_second(
    tmp_path, protected_header, encrypted
):
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission

    check, link = protected_header
    rows = [(t, check, link) for t in (0.1, 0.5, 1.5)]
    voice = Call(tmp_path / "audio.wav", 12000, 0.1, slot=1, encrypted=encrypted)
    (audio, _), *parts = listen_dmr.voice_calls([voice], rows, Transmission(0, 96000, 0, "dmr"))
    assert audio == voice
    assert [call.sample for call, _ in parts] == [4800, 24000, 72000]


def test_short_control_identifies_sites_only_after_all_checks():
    from airsweeper.synth.dmr_data import short_control

    rng = np.random.default_rng(17)
    for word, expected in [
        (
            2 << 24 | (1 << 12 | 13 << 5 | 22) << 10 | 512 | 77,
            {
                "variant": "Tier III",
                "model": "small",
                "network": 13,
                "site": 22,
                "registration_required": True,
                "common_slot_counter": 77,
            },
        ),
        (
            3 << 24 | (3 << 12 | 2 << 10 | 999) << 10,
            {"model": "huge", "network": 2, "site": 999, "composite_control": False},
        ),
        (
            10 << 24 | 303 << 12 | 54 << 4,
            {"variant": "Connect Plus", "network": 303, "site": 54, "service": "control channel"},
        ),
        (9 << 24 | 7 << 12 | 4 << 4, {"service": "traffic channel", "network": 7, "site": 4}),
        (
            15 << 24 | 16 << 16 | 9 << 8 | 11 << 3,
            {"variant": "Capacity Plus", "site": 11, "rest_slot": 9},
        ),
        (
            8 << 24 | 104 << 16 | 5 << 12 | 3 << 8 | 99,
            {
                "variant": "Hytera XPT",
                "free_repeater": 5,
                "priority_repeater": 3,
                "priority_hash": 99,
            },
        ),
    ]:
        rows, counts = listen_dmr.read(short_control(rng, word), 48000)
        [(_, check, fields)] = rows
        assert counts == (1, 0) and "CRC-8" in check and fields["slot"] is None
        assert fields["colour"] == 5 and expected.items() <= fields.items()
        assert int(fields["frame_hex"], 16) >> 12 == word and not fields["parties"]
    for damage in ("tact", "parity", "crc"):
        assert not listen_dmr.read(short_control(rng, 2 << 24, damage=damage), 48000)[0]


def test_linked_sites_and_repeater_assignments():
    from airsweeper.synth.dmr_data import signalling, vendor_control

    rng = np.random.default_rng(17)
    neighbour = 2 << 12 | 5 << 8 | 79
    local = (17 << 3 | 5) << 2 | 3
    parms = (6 << 19 | neighbour << 5).to_bytes(3)
    iq = signalling(
        rng,
        [
            (3, bytes([168, 0]) + parms + local.to_bytes(2) + bytes([0xCB, 1, 23])),
            (3, bytes([187, 16, 195, 42, 0x27, 0x39, 0, 0, 0, 0])),
            (3, bytes([74, 104, 0x28, 0, 111, 0, 0, 0, 0, 0])),
        ],
    )
    site, linked, xpt = [d for _, _, d in listen_dmr.read(iq, 48000)[0]]
    assert (site["network"], site["site"], site["partition"]) == (17, 5, 3)
    assert site["neighbour"] == {
        "model": "large",
        "network": 5,
        "site": 79,
        "connected": True,
        "confirmed_priority": 1,
        "adjacent_priority": 3,
        "channel": 279,
    }
    assert linked["linked_sites"] and linked["site"] == 5 and linked["rest_slot"] == 3
    assert linked["neighbours"] == [{"site": 2, "rest_slot": 7}, {"site": 3, "rest_slot": 9}]
    assert xpt["slot_states"][0] == {"logical_slot": 7, "state": 2, "target_hash": 111}
    assert not xpt["parties"]
    wide = vendor_control(rng, [4, 16, 0, 0, 0, 77, 8, 1, 1])
    row = listen_dmr.read(wide, 48000)[0][0][2]
    assert row["variant"] == "Linked Capacity Plus" and row["rest_slot"] == 8
    assert (row["source"], row["destination"], row["group"]) == (257, 77, True)
    grant = vendor_control(rng, [9, 104, 0x30, 0x42, 0, 77, 0, 1, 1], terminator=True)
    row = listen_dmr.read(grant, 48000)[0][0][2]
    assert row["type"] == "channel grant" and row["channel"] == 3 and row["free_repeater"] == 4
    assert row["source"] == 257 and row["destination"] == 77 and row["group"] is None


def test_hytera_tier_three_and_multiblock_capacity_activity():
    from airsweeper.synth.dmr_data import signalling

    rng = np.random.default_rng(62)
    initial = bytes([190, 16, 130, 255, 1, 2, 3, 4, 5, 6])
    final = bytes([190, 16, 66, 7, 8, 128, 9, 0, 0, 0])
    air = signalling(
        rng,
        [
            (3, bytes([153, 104, 0, 0, 0, 0, 36, 0, 0, 1])),
            (3, bytes([168, 8, 48, 0, 0, 0, 36, 0, 0, 9])),
            (3, bytes([232, 104, 48, 0, 0, 0, 36, 0, 0, 9])),
            (3, initial),
            (3, final),
            (3, initial),
            (3, bytes([190, 16, 67]) + final[3:]),
        ],
    )
    aloha, adjacent, protected, first, last, _, wrong = [
        d for _, _, d in listen_dmr.read(air, 48000)[0]
    ]
    assert aloha["variant"] == "Hytera Tier III" and aloha["site"] == 1 and aloha["network"] == 1
    assert adjacent["neighbour"]["channel"] == 9 and adjacent["variant"] == "Hytera Tier III"
    assert not protected["protected"] and protected["neighbour"]["channel"] == 9
    assert "activity" not in first and "activity" not in wrong
    assert [item["destination"] for item in last["activity"]] == list(range(1, 10))
    assert len(last["parties"]) == 9


def test_short_link_stored_once(tmp_path):
    from airsweeper.synth.dmr_data import short_control

    x = short_control(np.random.default_rng(17), 10 << 24 | 303 << 12 | 54 << 4)
    write_scene(tmp_path / "recordings", "short", x, 440000000, 48000)
    out = tmp_path / "saved"
    db = out / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "dmr-data",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
        "--save-data",
    ]
    for _ in range(2):
        assert cli.main(args) == 0
    with closing(sqlite3.connect(db)) as conn:
        [(variant, raw, fields)] = conn.execute(
            "select variant,raw,fields from messages where passed=1"
        )
        assert variant == "Connect Plus" and len(raw) == 5
        assert json.loads(fields)["decoded"]["network"] == 303


@pytest.mark.parametrize("options", [0x02, 0x42])
@pytest.mark.parametrize("evidence", ["voice LC header", "embedded LC", "terminator LC"])
def test_correctable_voice_signalling(tmp_path, options, evidence):
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth import fourfsk as f

    rng = np.random.default_rng(14)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    if evidence == "embedded LC":
        # Late entry. No header, two bad bits in the B burst's EMB code.
        bursts = f.dmr_superframe(rng, f.BS_VOICE, options)
        bursts[1][[108, 149]] ^= 1
    else:
        kind = f.LC_HEADER if evidence == "voice LC header" else f.TERMINATOR
        bursts = [f.dmr_header(kind, f.BS_DATA, options)]
        bursts[0][[98, 101, 159]] ^= 1  # damaged slot type, intact full LC
    first = [idle, *bursts, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    tx = Transmission(0, len(iq), 0, "dmr")
    call = Call(tmp_path / "voice.wav", 0, len(iq) / 48000, slot=1)
    rows, _ = listen_dmr.read(iq, 48000)
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.encrypted is bool(options & 64)
    assert fields["privacy_evidence"] == evidence
    assert voice.wav == (None if options & 64 else call.wav)
    assert voice.source == str(f.SOURCE) and voice.talkgroup == str(f.TALKGROUP)

    # Even a complete superframe with no PI cannot substitute for a failed LC.
    if evidence == "embedded LC":
        bursts[2][116:148] ^= 1
    else:
        bursts[0][:80] ^= 1
    rows, _ = listen_dmr.read(f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first))), 48000)
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice == call and "privacy_evidence" not in fields


def test_only_checked_encryption_blocks_voice(tmp_path):
    from dataclasses import replace

    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth.dmr_data import signalling_call

    rows, _ = listen_dmr.read(signalling_call(np.random.default_rng(5)), 48000)
    t, check, link = rows[0]
    tx = Transmission(0, 48000, 0, "dmr")
    call = Call(tmp_path / "audio.wav", 0, 1, slot=1)
    for evidence in (
        [],
        [(t, check, dict(link, slot=None))],
        [*rows, (t, check, dict(link, source=3))],
    ):
        saved, _ = _voice_call(call, evidence, tx)
        assert saved.encrypted is None and saved.wav == call.wav
    end = (t, check, dict(link, type="voice link terminator"))
    clear, _ = _voice_call(call, [end], tx)
    assert clear.encrypted is False and clear.wav == call.wav
    for later in (dict(link, protected=True), dict(link, type="privacy header")):
        held, _ = _voice_call(call, [*rows, (t + 0.3, check, later)], tx)
        assert held.encrypted is True and held.wav is None
    held, _ = _voice_call(replace(call, encrypted=True), rows, tx)
    assert held.encrypted is True and held.wav is None
    # A grid can span two slots. Neither a detector hint nor an unchecked
    # frame may overturn a checked clear link for this call.
    unchecked = (t + 0.3, "", dict(link, protected=True))
    saved, _ = _voice_call(call, [*rows, unchecked], replace(tx, encrypted=True))
    assert saved.encrypted is False and saved.wav == call.wav
    named = replace(call, source=str(link["source"]), talkgroup=str(link["destination"]))
    other = (t + 0.3, check, dict(link, source=3, protected=True))
    saved, _ = _voice_call(named, [*rows, other], tx)
    assert saved.encrypted is False and saved.wav == call.wav


@pytest.mark.parametrize(
    "evidence", ["clear", "PI header", "embedded LC", "decoder event", "damaged"]
)
def test_reverse_channel_in_burst_f(tmp_path, evidence):
    """ETSI TS 102 361-1 V2.6.1 clauses 9.3.2 and 6: single-fragment RC in F."""
    import wave

    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth import fourfsk as f

    rng = np.random.default_rng(42)
    bursts = f.dmr_superframe(rng, f.BS_VOICE, 0x40 if evidence == "embedded LC" else 0)
    rc = f.by_rows(f.bits_of(f.COLOUR << 3 | 4, 7), f.RESIDUE_16_7, 9)
    bursts[5][108:116], bursts[5][148:156] = rc[:8], rc[8:]
    if evidence == "damaged":
        bursts[2][116:148] ^= 1
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    first = [idle, *bursts, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    assert not privacy
    if evidence == "damaged":
        assert not rows
    else:
        [(_, check, link)] = rows
        assert check and link["kind"] == "voice" and link["type"] == "voice link header"
        assert link["protected"] is (evidence == "embedded LC")
    if evidence == "PI header":
        rows.append(
            (0.42, "checked", {"type": "privacy header", "slot": 1, "colour": 5, "protected": True})
        )
    path = tmp_path / "silent.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", ""))
        audio.writeframes(bytes(5760))
    tx = Transmission(0, len(iq), 0, "dmr")
    call = Call(path, 2880, 0.36, slot=1, encrypted=True if evidence == "decoder event" else None)
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx, privacy)
    if evidence == "damaged":
        assert voice.encrypted is None and voice.wav == path
    elif evidence == "clear":
        assert voice.encrypted is False and voice.wav == path
        assert fields["privacy_evidence"] == "embedded LC"
        assert (voice.source, voice.talkgroup) == (str(f.SOURCE), str(f.TALKGROUP))
    else:
        assert voice.encrypted is True and voice.wav is None
        assert fields["privacy_evidence"] == evidence


@pytest.mark.parametrize("step,lcss", [(1, 1), (2, 3), (3, 3), (4, 2)])
@pytest.mark.parametrize("colour", [5, 6])
@pytest.mark.parametrize("code", ["CC 05", ""])
def test_late_emb_privacy_after_damaged_fragment(tmp_path, colour, code, step, lcss):
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth import fourfsk as f

    rng = np.random.default_rng(9)
    bursts = f.dmr_superframe(rng, f.BS_VOICE)
    bursts[1][108] ^= 1
    bursts[2][116:148] ^= 1  # Leave no complete embedded LC to override PI.
    # Check every LC fragment in B through E. Single-fragment F is Reverse
    # Channel signalling under ETSI TS 102 361-1 V2.6.1 clauses 9.3.2 and 6.
    private = f.by_rows(f.bits_of(colour << 3 | 4 | lcss, 7), f.RESIDUE_16_7, 9)
    bursts[step][108:116], bursts[step][148:156] = private[:8], private[8:]
    rc = f.by_rows(f.bits_of(f.COLOUR << 3 | 4, 7), f.RESIDUE_16_7, 9)
    bursts[5][108:116], bursts[5][148:156] = rc[:8], rc[8:]
    bursts = [*bursts, *bursts]  # Two matching superframes corroborate the indication.
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    first = [idle, f.dmr_header(f.LC_HEADER, f.BS_DATA), *bursts, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    assert len(rows) == 1 and not rows[0][2]["protected"]
    assert len(privacy) == 1
    tx = Transmission(0, len(iq), 0, "dmr")
    call = Call(tmp_path / "audio.wav", 0, len(iq) / 48000, slot=1, code=code)
    (voice, fields), *separate = listen_dmr.voice_calls([call], rows, tx, privacy)
    assert fields["colour"] == 5
    if colour == 5:
        assert voice.encrypted is True and voice.wav is None and not separate
    else:
        assert voice.encrypted is False and voice.wav == call.wav
        [(event, info)] = separate
        assert event.encrypted and event.slot == 1 and info["colour"] == 6
        # Burst A follows the link header by one 60 ms slot cycle.
        assert abs(event.sample / 48000 - rows[0][0] - (step + 1) * 0.06) < 0.001


def test_slotless_anonymous_wav_cannot_take_another_calls_link(tmp_path):
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth.dmr_data import signalling_call

    rows, _ = listen_dmr.read(signalling_call(np.random.default_rng(5)), 48000)
    link = rows[0][2]
    tx = Transmission(0, 48000, 0, "dmr")
    named = Call(tmp_path / "one.wav", 0, 0.5, 1, str(link["destination"]), str(link["source"]))
    anonymous = Call(tmp_path / "two.wav", 24000, 0.5)
    calls = [named, anonymous]
    clear, _ = _voice_call(named, rows, tx, decoded=calls)
    assert clear.encrypted is False and clear.wav == named.wav
    saved, _ = _voice_call(anonymous, rows, tx, decoded=calls)
    assert saved.encrypted is None and saved.wav == anonymous.wav
    assert not saved.source and not saved.talkgroup


def test_pi_destination_stays_with_the_checked_burst(tmp_path):
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission
    from airsweeper.synth.dmr_data import signalling

    iq = signalling(np.random.default_rng(9), [(0, bytes(7) + (23).to_bytes(3))])
    rows, _ = listen_dmr.read(iq, 48000)
    tx = Transmission(0, len(iq), 0, "dmr")
    call = Call(tmp_path / "audio.wav", 0, 0.2, slot=1, talkgroup="24", code="CC 05")
    (voice, _), (event, fields) = listen_dmr.voice_calls([call], rows, tx)
    assert voice.wav == call.wav and voice.encrypted is None
    assert event.talkgroup == "23" and event.encrypted and fields["colour"] == 5
    assert fields["parties"][0]["value"] == "23"


@pytest.mark.parametrize("other", [{"slot": 2}, {"colour": 6}])
def test_other_slot_or_colour_cannot_retime_a_wav(monkeypatch, tmp_path, other):
    from airsweeper.listen.decoder import Call, _locate
    from airsweeper.listen.sync import Transmission

    link = {"type": "voice link header", "source": 1, "destination": 2, "slot": 1, "colour": 5}
    link.update(other)
    monkeypatch.setattr(listen_dmr, "read", lambda *_: ([(6, "checked", link)], (1, 0)))
    tx = Transmission(0, 8 * 48000, 0, "dmr")
    call = Call(tmp_path / "audio.wav", 0, 1, 1, "2", "1", "CC 05")
    calls, _ = _locate(tx, np.zeros(tx.stop, "c8"), [call], [])
    assert calls == [call]


LRRP_FIX = bytes([13, 23, 0x23, 7, 0x34]) + (
    (2031 << 26) | (2 << 22) | (3 << 17) | (4 << 12) | (5 << 6) | 6
).to_bytes(5) + bytes([0x66, 0x90, 0, 0, 0, 0xF0, 0, 0, 0, 0x6C, 10, 64, 0x56, 45, 0x38])  # fmt: skip


def _motorola(kind, message):
    """An invented extended header and the rest of the message after its three octets."""
    message += bytes(max(0, 3 - len(message)))
    return bytes([31, 16, 2, 1, kind, 0, 7]) + message[:3], message[3:]


@pytest.mark.parametrize("kind", [7, 8, 10])
@pytest.mark.parametrize("confirmed", [False, True])
def test_motorola_location_behind_an_extended_header_names_its_sender(kind, confirmed):
    from airsweeper.synth.dmr_data import packet

    head, rest = _motorola(17, LRRP_FIX)
    rng = np.random.default_rng(8)
    options = {"confirmed": confirmed, "service": (None, rest, False), "extended": head}
    first, second = [d for _, _, d in listen_dmr.read(packet(rng, kind, **options), 48000)[0]]
    assert first["payload_state"] == "complete" and first["message_check"] == "CRC-32"
    assert (first["latitude"], first["longitude"]) == (-11.25, -22.5)
    assert first["speed_kmh"] == 37.8 and first["course_deg"] == 90
    assert first["fix_time"] == "2031-02-03T04:05:06+00:00"
    assert first["source"] == 1 and first["position_format"] == "dmr-lrrp"
    assert second["type"] == "proprietary header" and second["source"] == 1
    assert bytes.fromhex(second["frame_hex"])[:10] == head

    air = packet(rng, kind, damage="message", **options)
    broken = listen_dmr.read(air, 48000)[0][0][2]
    assert broken["payload_state"] == "incomplete" and "latitude" not in broken
    assert broken["payload_reason"] == "message check failed" and "blocks_hex" not in broken


def test_signalled_encryption_keeps_who_and_how_much_but_no_content():
    from airsweeper.synth.dmr_data import packet

    secret = b"made-up secret"
    head = bytes([0x4F, 16, 0x11, 9, 0, 0, 1, 2, 3, 4])
    air = packet(
        np.random.default_rng(8), confirmed=True, service=(4007, secret, False), extended=head
    )
    for _, _, fields in listen_dmr.read(air, 48000)[0]:
        assert fields["protected"] and fields["algorithm"] == "RC4" and fields["key_id"] == 9
        assert fields["protection"] == "encrypted" and fields["encrypted"] is True
        assert (fields["source"], fields["destination"]) == (1, 2)
        assert not {"frame_hex", "blocks_hex", "checked_blocks", "extended_hex"} & set(fields)
        assert secret.hex() not in str(fields) and "text" not in fields


def test_basic_privacy_is_obfuscation_and_keeps_decoded_payload():
    from airsweeper.synth.dmr_data import packet

    secret = b"made-up secret"
    head = bytes([0x4F, 104, 1, 9, 0, 0, 1, 2, 3, 4])
    air = packet(
        np.random.default_rng(8), confirmed=True, service=(4007, secret, False), extended=head
    )
    rows = [fields for _, _, fields in listen_dmr.read(air, 48000)[0]]
    assert all(row["algorithm"] == "Hytera basic" and row["key_id"] == 9 for row in rows)
    assert all(row["protection"] == "obfuscated" and row["encrypted"] is False for row in rows)
    assert all(row["protected"] is False for row in rows)
    (fields,) = [row for row in rows if row.get("payload_state") == "complete"]
    assert "blocks_hex" in fields and "extended_hex" in fields


@pytest.mark.parametrize(
    "damage", [{"no_sync": [1, 3]}, {"blurred": [2, 3]}, {"no_sync": [2], "blurred": [3]}]
)
def test_packet_survives_a_damaged_sync_or_symbol(damage):
    from airsweeper.synth.dmr_data import packet

    text = "a made-up message".encode("utf-16-be")
    air = packet(np.random.default_rng(8), 8, confirmed=True, service=(5016, text, True), **damage)
    [(_, _, fields)] = listen_dmr.read(air, 48000)[0]
    assert fields["text"] == "a made-up message" and fields["payload_state"] == "complete"


def test_a_lost_block_is_reported_and_filled_by_the_senders_retry():
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(8)
    text = "a made-up message".encode("utf-16-be")
    options = {"confirmed": True, "service": (5016, text, True)}
    first = packet(rng, lost=[2], **options)
    [(_, _, fields)] = listen_dmr.read(first, 48000)[0]
    assert "text" not in fields and fields["payload_state"] == "incomplete"
    assert fields["blocks_received"] == fields["blocks"] - 1
    assert [i for i, _ in fields["checked_blocks"]] == [
        i for i in range(fields["blocks"]) if i != 1
    ]
    assert fields["payload_reason"] and "blocks_hex" not in fields

    retry = packet(rng, only=[1], **options)
    lost, joined = [d for _, _, d in listen_dmr.read(np.r_[first, retry], 48000)[0]]
    assert "text" not in lost
    assert joined["text"] == "a made-up message" and joined["blocks_received"] == 1
    # Without block checks nothing may be joined.
    options["confirmed"] = False
    pair = np.r_[packet(rng, lost=[2], **options), packet(rng, only=[1], **options)]
    assert not any("text" in d for _, _, d in listen_dmr.read(pair, 48000)[0])


def test_data_terminator_names_both_radios():
    from airsweeper.synth.dmr_data import vendor_control

    raw = bytes([48, 0, 0, 0, 2, 0, 0, 1, 0x63])
    air = vendor_control(np.random.default_rng(5), raw, terminator=True)
    [(_, _, fields)] = listen_dmr.read(air, 48000)[0]
    assert fields["type"] == "data terminator" and fields["sequence"] == 3
    assert (fields["source"], fields["destination"], fields["group"]) == (1, 2, False)
    unknown = bytes([12, 77, 1, 2, 3, 4, 5, 6, 7])
    [(_, _, fields)] = listen_dmr.read(vendor_control(np.random.default_rng(5), unknown), 48000)[0]
    assert fields["frame_hex"] == unknown.hex() and fields["undecoded"] == "link control format"


def _hdap(service, opcode, body):
    data = opcode.to_bytes(2) + len(body).to_bytes(2) + body
    return bytes([service]) + data + bytes([(0x32 - sum(data)) & 255, 3])


def test_application_documents_from_made_up_bytes():
    from airsweeper import listen_dmr_data as data

    fix = data.lrrp(LRRP_FIX)
    assert fix["result"] == "success" and fix["request_id"] == "07"
    # A cut or unknown field is reported. It never becomes a value.
    assert data.lrrp(LRRP_FIX[:-1])["undecoded"] and "latitude" not in data.lrrp(LRRP_FIX[:-1])
    refused = data.lrrp(bytes([11, 4, 0x23, 7, 0x37, 16]))
    assert refused["result"] == "no GPS" and "latitude" not in refused
    assert data.lrrp(bytes([13, 2, 0xFE, 0]))["undecoded"].endswith("0xfe")
    assert data.lrrp(bytes([9, 5, 0x23, 1, 0x34, 0x31, 30]))["interval_s"] == 30

    record = b"A040506030231N1015.0000W02030.0000010090"
    report = data.hytera(_hdap(8, 0xA002, bytes(10) + record))
    assert report["latitude"] == 10.25 and report["longitude"] == -20.5
    assert report["speed_kmh"] == 18.52 and report["course_deg"] == 90
    assert report["fix_time"] == "2031-02-03T04:05:06+00:00"
    broken = bytearray(_hdap(8, 0xA002, bytes(10) + record))
    broken[30] ^= 1
    assert data.hytera(bytes(broken)) == {"undecoded": "Hytera message sum"}
    stale = data.hytera(_hdap(8, 0xA002, bytes(10) + b"V" + record[1:]))
    assert "latitude" not in stale and stale["undecoded"] == "no valid position"
    sent = data.hytera(_hdap(9, 0xA1, bytes(4) + bytes([10, 0, 0, 2, 10, 0, 0, 1]) + "hi".encode("utf-16-le")))  # fmt: skip
    assert (sent["text"], sent["text_source"], sent["text_destination"]) == ("hi", 1, 2)

    # Unknown services keep a reason beside their raw blocks.
    assert data.udp(4008, b"x")["undecoded"] == "UDP port 4008"
    registered = data.ars(bytes([0, 8, 0xF0, 0x20, 3]) + b"123" + bytes([0, 0]))
    assert (
        registered["registered_device"] == "123" and registered["action"] == "device registration"
    )
    body = bytes([0xE0, 0, 0x85, 4]) + "\r\nhello".encode("utf-16-le")
    message = data.tms(len(body).to_bytes(2) + body)
    assert message["text"] == "hello" and message["sequence"] == 5
    assert data.tms(len(body).to_bytes(2) + body[:-1])["undecoded"] == "text length"

    lip = (1 << 76 | (2**25 - 2**21) << 51 | 2**20 << 27 | 2 << 24 | 20 << 17 | 4 << 13).to_bytes(
        10
    )
    short = data.lip(lip)
    assert (short["latitude"], short["longitude"]) == (11.25, -22.5) and short["course_deg"] == 90
    assert "latitude" not in data.lip((7 << 24).to_bytes(10))


def test_a_response_with_block_flags_does_not_stop_the_cut():
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(8)
    flags = bytes([0, 0, 0, 0, 0, 0, 0, 5])
    text = packet(rng, service=(5016, "after".encode("utf-16-be"), True))
    answer, after = [
        d for _, _, d in listen_dmr.read(np.r_[packet(rng, answer=flags), text], 48000)[0]
    ]
    assert answer["type"] == "response" and answer["payload_state"] == "complete"
    assert answer["block_flags_hex"] == flags.hex() and answer["message_check"] == "CRC-32"
    assert after["text"] == "after"
    [(_, _, broken)] = listen_dmr.read(packet(rng, answer=flags, damage="message"), 48000)[0]
    assert broken["payload_state"] == "incomplete" and "block_flags_hex" not in broken


def test_one_odd_packet_keeps_the_rest_of_the_cut(monkeypatch):
    from airsweeper.synth.dmr_data import packet

    rng = np.random.default_rng(8)
    parts = [packet(rng, service=(5016, t.encode("utf-16-be"), True)) for t in ("odd", "next")]
    payload = listen_dmr._payload

    def fail(header, pdu, extended=None):
        if "odd".encode("utf-16-be") in pdu:
            raise IndexError
        return payload(header, pdu, extended)

    monkeypatch.setattr(listen_dmr, "_payload", fail)
    odd, following = [d for _, _, d in listen_dmr.read(np.concatenate(parts), 48000)[0]]
    assert odd["payload_state"] == "incomplete" and "IndexError" in odd["payload_reason"]
    assert odd["source"] == 1 and "text" not in odd and following["text"] == "next"


def test_a_motorola_message_shorter_than_its_fill_is_refused():
    from airsweeper.synth.base import crc

    head = bytes([31, 16, 2, 1, 17, 0, 7, 13, 0, 0])
    swapped = np.frombuffer(head[3:] + bytes(7), np.uint8).reshape(-1, 2)[:, ::-1]
    check = crc(np.unpackbits(swapped), 0x04C11DB7, 32).to_bytes(4, "little")
    pdu = head + bytes(8) + check
    header = {"packet_format": 2, "sap": 9, "padding_bits": 64}
    assert listen_dmr._payload(dict(header), pdu, head)["payload_bits"] == 0
    # The fill reaches back into the header.
    assert listen_dmr._payload(dict(header, padding_bits=100), pdu, head) is None


# Report documents: answer to one request, triggered, unsolicited. The last two need no request.
@pytest.mark.parametrize(
    ("document", "action"),
    [
        (7, "immediate location report"),
        (13, "triggered location report"),
        (19, "unsolicited location report"),
    ],
)
@pytest.mark.parametrize("route", ["IP", "compressed", "answer to another port", "Motorola"])
def test_location_reports_are_read_by_every_route(document, action, route):
    from airsweeper.synth.dmr_data import packet

    place = bytes([0x10, 0, 0, 0, 0xF0, 0, 0, 0])
    speeds = bytes([0x6C, 20, 64, 0x56, 135])
    shapes = {
        7: bytes([0x51]) + place + bytes([5, 0]),
        13: bytes([0x66]) + place,
        19: bytes([0x6A]) + place + bytes([0x81, 0, 64, 3, 0]),
    }
    body = shapes[document] + speeds
    if document != 19:
        body = bytes([0x23, 9]) + body
    message = bytes([document, len(body)]) + body
    options = {"service": (4001, message, False)}
    if route == "compressed":
        # Port identifiers of zero put both ports in the compressed header.
        ports = (4001).to_bytes(2) * 2
        options = {"service": (None, bytes([0, 1, 0x11, 0, 0]) + ports + message, True)}
    elif route == "answer to another port":
        options = {
            "service": (None, bytes([0, 1, 0x11, 0, 0, 0x0F, 0xA1, 0xC0, 0]) + message, True)
        }
    elif route == "Motorola":
        head, rest = _motorola(17, message)
        options = {"service": (None, rest, False), "extended": head}
    air = packet(np.random.default_rng(8), 8, confirmed=True, **options)
    fields = listen_dmr.read(air, 48000)[0][0][2]
    assert fields["action"] == action and "undecoded" not in fields
    assert (fields["latitude"], fields["longitude"]) == (11.25, -22.5)
    assert fields["speed_kmh"] == 73.8 and fields["course_deg"] == 270
    assert fields["source"] == 1 and fields["position_format"] == "dmr-lrrp"
    assert fields.get("altitude_m") == (128.5 if document == 19 else None)


def test_text_location_in_a_motorola_header():
    from airsweeper import listen_dmr_data as data

    record = b"A040506030231N1015.0000W02030.0000"
    head, rest = _motorola(1, b"?" + record + b"#")
    fix = data.mnis(head, rest)
    assert (fix["latitude"], fix["longitude"]) == (10.25, -20.5)
    assert fix["position_format"] == "dmr-locn" and "speed_kmh" not in fix
    assert fix["fix_time"] == "2031-02-03T04:05:06+00:00"
    head, rest = _motorola(1, LRRP_FIX)
    assert data.mnis(head, rest)["position_format"] == "dmr-lrrp"


def _downlink(bursts, second=None, *, seed=3, noise=0.05, offset=150):
    rng = np.random.default_rng(seed)
    iq = fourfsk.dmr_iq(fourfsk.dmr_downlink(rng, bursts, second or bursts))
    iq = iq * np.exp(2j * np.pi * offset * np.arange(iq.size) / 48000)
    return iq + mix([], 0, 48000, iq.size / 48000, rng, noise_rms=noise)


@pytest.mark.parametrize(("wrong", "read"), [((99,), 1), ((99, 160), 1), ((99, 103, 160), 0)])
def test_a_control_message_survives_two_wrong_bits_in_its_slot_code(wrong, read):
    message = fourfsk.csbk(61, fourfsk.bits_of(0x123456789A, 64))
    burst = fourfsk.dmr_data(3, message, fourfsk.BS_DATA)
    burst[list(wrong)] ^= 1
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    rows, counts = listen_dmr.read(_downlink([idle, burst, idle]), 48000)
    assert counts == (2 * read, 0)
    assert len(rows) == 2 * read
    for _, _, fields in rows:
        assert (fields["opcode"], fields["colour"]) == (61, fourfsk.COLOUR)
        assert (fields["slot_check"], fields["crc"]) == ("corrected", "pass")


@pytest.mark.parametrize("inner_hz", [500, 800])
def test_control_at_off_nominal_deviation(inner_hz):
    rng = np.random.default_rng(3)
    message = fourfsk.csbk(61, fourfsk.bits_of(0x123456789A, 64))
    burst = fourfsk.dmr_data(fourfsk.CSBK, message, fourfsk.BS_DATA)
    burst[99] ^= 1
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    bits = fourfsk.dmr_downlink(rng, [idle, *[burst] * 8, idle], [idle] * 10)
    iq = fourfsk.four_level(bits, 10, 48000, inner_hz, fourfsk.rrc_taps(10, 0.2, 12))
    noise = mix([], 0, 48000, iq.size / 48000, rng, noise_rms=0.5)
    rows, counts = listen_dmr.read(iq + noise, 48000)
    assert counts == (8, 0)
    assert [(f["slot"], f["opcode"], f["slot_check"], f["crc"]) for _, _, f in rows] == [
        (1, 61, "corrected", "pass")
    ] * 8


def test_alternating_slot_calls_keep_air_order():
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    start = fourfsk.dmr_header(fourfsk.LC_HEADER, fourfsk.BS_DATA)
    end = fourfsk.dmr_header(fourfsk.TERMINATOR, fourfsk.BS_DATA)
    rows, _ = listen_dmr.read(_downlink([idle, start, end, idle]), 48000)
    assert [(f["slot"], f["type"]) for _, _, f in rows] == [
        (1, "voice link header"),
        (2, "voice link header"),
        (1, "voice link terminator"),
        (2, "voice link terminator"),
    ]


def test_a_repaired_slot_code_proves_nothing_alone():
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    message = fourfsk.csbk(61, fourfsk.bits_of(0x123456789A, 64))
    message[-1] ^= 1  # a CRC that does not match
    broken = fourfsk.dmr_data(3, message, fourfsk.BS_DATA)
    broken[99] ^= 1
    # The type of the burst is only a guess here, so this is no failed CRC either.
    assert listen_dmr.read(_downlink([idle, *[broken] * 4, idle]), 48000) == ([], (0, 0))
    idle[99] ^= 1
    assert listen_dmr.read(_downlink([idle] * 100), 48000) == ([], (0, 0))


def test_a_packet_is_read_when_the_slot_code_of_its_header_is_damaged():
    from airsweeper.synth.dmr_data import packet

    iq = packet(np.random.default_rng(23), confirmed=True, wrong_code=(0,))
    [(_, _, fields)] = listen_dmr.read(iq, 48000)[0]
    assert fields["slot_check"] == "corrected"
    assert (fields["payload_state"], fields["text"]) == ("complete", "synthetic message")


def test_an_idle_base_station_is_named_once_with_its_time_on_air():
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    iq = _downlink([idle] * 100)
    rows, counts = listen_dmr.read(iq, 48000)
    assert counts == (0, 0)  # an idle message has no CRC to count
    [(at, check, fields)] = rows
    assert at < 0.1 and check
    assert (fields["type"], fields["colour"]) == ("idle", fourfsk.COLOUR)
    assert fields["duration_s"] == pytest.approx(6, abs=0.1)

    # A cut that overlaps the last one owns only what comes after it.
    [(at, _, fields)] = listen_dmr.read(iq, 48000, data_owned=2.0)[0]
    assert 2 <= at < 2.1 and fields["duration_s"] == pytest.approx(4, abs=0.1)


def test_idle_needs_the_fixed_message_and_a_whole_second():
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    rng = np.random.default_rng(4)
    other = [
        fourfsk.dmr_data(fourfsk.DATA_IDLE, rng.permutation(fourfsk.IDLE), fourfsk.BS_DATA)
        for _ in range(60)
    ]
    assert not listen_dmr.read(_downlink(other), 48000)[0]
    damaged = idle.copy()
    damaged[:98:3] ^= 1  # more than the product code can repair
    assert not listen_dmr.read(_downlink([damaged] * 60), 48000)[0]
    assert not listen_dmr.read(_downlink([idle] * 14), 48000)[0]
    # Two short stretches with a break between them do not make one long one.
    assert not listen_dmr.read(_downlink([*[idle] * 14, *other[:12], *[idle] * 14]), 48000)[0]


def test_a_base_station_with_one_busy_slot_is_not_idle():
    control = trunking.make_dmr_tier3(np.random.default_rng(1), 4)
    call = fourfsk.make_dmr_base(np.random.default_rng(1), 4)
    for iq in (control, call):
        assert "idle" not in {fields["type"] for _, _, fields in listen_dmr.read(iq, 48000)[0]}


@pytest.mark.parametrize("busy", [34, 100])
def test_a_slot_that_becomes_busy_ends_the_idle_stretch(busy):
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    rng = np.random.default_rng(4)
    other = [
        fourfsk.dmr_data(fourfsk.DATA_IDLE, rng.permutation(fourfsk.IDLE), fourfsk.BS_DATA)
        for _ in range(busy)
    ]
    second = [*[idle] * 34, *other, *[idle] * 34]
    rows, _ = listen_dmr.read(_downlink([idle] * len(second), second), 48000)
    found = [(at, fields["duration_s"]) for at, _, fields in rows if fields["type"] == "idle"]
    assert [length for _, length in found] == pytest.approx([2, 2], abs=0.1)
    assert found[1][0] == pytest.approx((34 + busy) * 0.06, abs=0.1)


@pytest.mark.parametrize("privacy_source", ["clear", "PI header", "EMB indication"])
def test_hytera_group_call(tmp_path, monkeypatch, privacy_source):
    from airsweeper.detectors.fourfsk import read_dmr
    from airsweeper.listen.decoder import Call
    from airsweeper.listen.sync import Transmission, receive
    from airsweeper.synth import fourfsk as f

    rng = np.random.default_rng(32)
    monkeypatch.setattr(f, "link_control", lambda options: [0, 0x68, options, 0, 1, 3, 0, 2, 4])
    header = f.dmr_header(f.LC_HEADER, f.BS_DATA, 2)
    bursts = f.dmr_superframe(rng, f.BS_VOICE, 2)
    if privacy_source == "EMB indication":
        bursts[2][116:148] ^= 1  # Leave no complete embedded LC to override PI.
        pi = f.by_rows(f.bits_of(f.COLOUR << 3 | 4 | 2, 7), f.RESIDUE_16_7, 9)
        bursts[4][108:116], bursts[4][148:156] = pi[:8], pi[8:]
        bursts = [*bursts, *bursts]
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    first = [idle, header, *bursts, idle]
    if privacy_source == "PI header":
        bits = np.zeros(80, np.uint8)
        check = f.crc(bits, 0x1021, 16) ^ 0xFFFF ^ 0x6969
        first.insert(1, f.dmr_data(0, np.r_[bits, f.bits_of(check, 16)], f.BS_DATA))
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    if privacy_source == "PI header":
        assert rows[0][2]["type"] == "privacy header"
    if privacy_source == "clear":
        reading = read_dmr(receive(iq))
        assert reading and reading.private is False
    links = [link for _, _, link in rows if link["type"] == "voice link header"]
    assert [link["kind"] for link in links] == (
        ["data"] if privacy_source == "EMB indication" else ["data", "voice"]
    )
    for link in links:
        assert link["group"]
        assert (link["service_options"], link["destination"], link["source"]) == (2, 259, 516)
    tx = Transmission(0, len(iq), 0, "dmr")
    call = Call(tmp_path / "voice.wav", 0, len(iq) / 48000, slot=1)
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx, privacy)
    assert voice.encrypted is (privacy_source != "clear")
    assert voice.wav == (call.wav if privacy_source == "clear" else None)
    if privacy_source != "clear":
        assert fields["privacy_evidence"] == privacy_source

"""Private search sync against a disposable server. All inputs are invented."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import cli, listen_embed, listen_search, listen_store
from airsweeper.synth import (
    fsk_checks,
    fusion,
    listen_modes,
    lora,
    modes,
    narrow_voice,
    qam_packet,
    scene,
    srd,
    uat,
    vdlreader,
)
from airsweeper.synth.base import bits_of
from airsweeper.synth.scene import write_scene
from tests.mobile_broadcast import wide_lte
from tests.test_calling_sensor_metadata import _bidcos_ack
from tests.test_listen_service_telemetry import (
    MARKERS,
    assert_no_payload,
    attributes,
    metric_points,
)
from tests.test_telemetry import signals
from tests.test_vdl_acars_apps import _embedded
from tests.uat_frames import FIS_B_FRAME, ground_bytes, ground_frame

pytest_plugins = ("tests.test_listen_service_telemetry",)


def test_filter_and_permissions(tmp_path):
    assert listen_embed.prose("Please remember the spare batteries.")
    assert listen_embed.prose("Please send 2 spare batteries.")
    assert listen_embed.prose("The spare batteries are in Box 12.")
    for value in (
        "Please report to unit 3A",
        "Please check the value 2.5",
        "driver 123 is on the way",
        "Store this CALL in the file",
        "here is the new road A23",
        "Please send 2 crews to gate 12",
        "CALL THE DUTY TEAM AT 1200",
        "BAD DATA INFO CALL",  # Four words with a request word can also be a status.
    ):
        assert listen_embed.prose(value)
    for value in (
        "Please drive to 12 north 34 west.",
        "Please send to grid 42",
        "Please visit the site.example now",
        "new!",
        "<tag>text</tag>",
        "BAD DATA INFO CODE",
        "ALERT 123 456 789",
    ):
        assert not listen_embed.prose(value)
    settings = tmp_path / "config"
    settings.write_text("private")
    settings.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        listen_search.private(settings)


@pytest.fixture
def postgres(postgres_template, tmp_path):
    """Give each test its own copy of the empty schema and search extensions."""
    from tests.viewer.data import servers

    try:
        with servers.copy(postgres_template, "one_test") as own, servers.connect(own) as conn:
            dsn = tmp_path / "local"
            dsn.write_text(own)
            dsn.chmod(0o600)
            yield conn, dsn
    finally:
        # Roles belong to the whole server and outlive the database that held their grants.
        with servers.connect(postgres_template) as pg:
            pg.execute(f"DROP ROLE IF EXISTS example_read, example_edit, {servers.READER}")


def test_sync_checks_broadcast_observations(postgres, tmp_path):
    pg, dsn = postgres
    centre, rate = 1840000000, 10000000
    write_scene(tmp_path, "invented", wide_lte(), centre, rate)
    path = tmp_path / "harvest.db"
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{centre + 600000}:200000:metadata-lte",
                str(tmp_path),
            ]
        )
        == 0
    )
    # Populate the observation shapes produced by the other broadcast writers,
    # including declarations and measurements without an in-signal check.
    measurements = [
        (
            "nr",
            "metadata-nr",
            "broadcast",
            {"transmitters": [{"pci": 2, "sib1": "no checked SIB1"}]},
        ),
        ("nr", "metadata-nr", "declared", {}),
        ("dvb-t", "dvbt-tps", "checked", {"blocks": 1}),
        ("unknown", "dvbt-tps", "measured", {"blocks": 0}),
        ("lte", "metadata-lte", "declared", {}),
        ("nr", "other", "broadcast", {"transmitters": [{"pci": 2}]}),
    ]
    rds = {"check": "RDS block checks and offset sequence", "pi": "FACE", "blocks": 5}
    dab = {"check": "DAB FIB CRC", "fic_blocks": 2, "eid": 0xF0F1}
    gsm = {
        "check": "GSM SCH parity and SI3 Fire code",
        "bsic": 37,
        "lac": 42,
        "cell_id": 17,
        "mcc": "001",
        "mnc": "01",
        "arfcn": 15,
    }
    public = [
        ("rds", "metadata-rds", "checked", rds),
        ("rds", "metadata-wfm", "checked", rds),
        ("dab", "metadata-dab", "checked", dab),
        ("gsm", "metadata-gsm", "checked", gsm),
        ("rds", "metadata-rds", "declared", rds),  # a passing flag cannot certify a declaration
        ("dab", "metadata-gsm", "checked", dab),  # correct check, wrong writer
        ("dab", "metadata-dab", "checked", {**dab, "fic_blocks": 1}),
        ("gsm", "metadata-gsm", "checked", {**gsm, "cell_id": None}),
    ]
    inputs = [
        (mode, decoder, kind, {"facts": facts}) for mode, decoder, kind, facts in measurements
    ] + [
        (mode, decoder, kind, {"passed": True, **fields}) for mode, decoder, kind, fields in public
    ]
    with listen_store.run(path, {}) as (db, run), db:
        listen_store.insert(
            db,
            run,
            tmp_path,
            [
                (
                    "observations",
                    {
                        "mode": mode,
                        "decoder": decoder,
                        "classification": kind,
                        "metadata_only": True,
                        "utc": "2025-01-01T00:00:00Z",
                        "frequency_hz": centre,
                        "sample_offset": i,
                        **fields,
                    },
                )
                for i, (mode, decoder, kind, fields) in enumerate(inputs)
            ],
            {"path": "invented-observations"},
        )
    assert cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]) == 0
    rows = pg.execute("""SELECT d.name, e.fields->>'classification', e.checked::text,
        e.fields->>'check' FROM radio.event e JOIN radio.decoder d ON d.id=e.decoder_id""").fetchall()
    assert sorted(rows) == sorted(
        [
            ("metadata-lte", "broadcast", "passed", "LTE PBCH CRC and SIB1 transport CRC"),
            ("metadata-lte", "declared", "none", None),
            ("metadata-nr", "broadcast", "passed", "NR PBCH CRC"),
            ("metadata-nr", "declared", "none", None),
            ("dvbt-tps", "checked", "passed", "DVB-T TPS BCH"),
            ("dvbt-tps", "measured", "none", None),
            ("other", "broadcast", "none", None),
            ("metadata-rds", "checked", "passed", rds["check"]),
            ("metadata-wfm", "checked", "passed", rds["check"]),
            ("metadata-dab", "checked", "passed", dab["check"]),
            ("metadata-gsm", "checked", "passed", gsm["check"]),
            ("metadata-rds", "declared", "none", rds["check"]),
            ("metadata-gsm", "checked", "none", dab["check"]),
            ("metadata-dab", "checked", "none", dab["check"]),
            ("metadata-gsm", "checked", "none", gsm["check"]),
        ]
    ), "expected native broadcast CRC and BCH verdicts in the search copy"


def test_sync_retains_colliding_decoded_keys(postgres, tmp_path, capsys):
    pg, dsn = postgres
    path = tmp_path / "example.db"
    decoded = {
        "part\0": "NUL key",
        "part\ufffd": "literal key",
        "part\ufffd#2": "literal suffix",
        "part\0#3": "non-colliding NUL key",
        "nested": [{"\0\ufffd": "first", "\ufffd\0": "second\0"}],
    }
    with listen_store.run(path, {}) as (db, run), db:
        listen_store.insert(
            db,
            run,
            tmp_path,
            [
                (
                    "observations",
                    {
                        "mode": "example",
                        "utc": "2025-01-01T00:00:00Z",
                        "frequency_hz": 100000,
                        "sample_offset": 10,
                        "decoded": decoded,
                    },
                )
            ],
            {"path": "example"},
        )
        assert (
            json.loads(db.execute("SELECT fields FROM observations").fetchone()[0])["decoded"]
            == decoded
        )

    args = ["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]
    assert cli.main(args) == 0
    [(stored,)] = pg.execute("SELECT fields->'decoded' FROM radio.event").fetchall()
    assert stored == {
        "part\ufffd": "literal key",
        "part\ufffd#2": "literal suffix",
        "part\ufffd#3": "non-colliding NUL key",
        "part\ufffd#4": "NUL key",
        "nested": [{"\ufffd\ufffd": "first", "\ufffd\ufffd#2": "second\ufffd"}],
    }, "decoded fields must survive NUL key collisions"
    capsys.readouterr()
    assert cli.main(args) == 0
    assert "read 1 written 0 skipped 1" in capsys.readouterr().out


def test_search_sync(postgres, tmp_path, monkeypatch, capsys):
    pg, dsn = postgres
    paths = [tmp_path / "a.db", tmp_path / "b.db"]
    args = ["listen", "sync", "--dsn-file", str(dsn)]
    for path in paths:
        args.extend(["--database", str(path)])
        with listen_store.run(path, {}) as (db, r):
            row = {
                "mode": "example",
                "utc": "2025-01-01T00:00:00Z",
                "frequency_hz": 100000,
                "sample_offset": 10,
            }
            data = dict(
                row,
                passed=True,
                check="test",
                decoded={"text": "Please remember the spare batteries."},
                parties=[
                    {"scheme": "sensor", "value": v, "role": "device"} for v in ("001", "002")
                ],
                measurements=[
                    {
                        "name": "heat",
                        "value": 15,
                        "unit": "K",
                        "party": {"scheme": "sensor", "value": "002"},
                    }
                ],
                decoder_version="test-reader",
                level_db=-44,
                width_hz=6000,
            )
            listen_store.insert(
                db,
                r,
                tmp_path,
                [
                    ("observations", row),
                    ("messages", data),
                    (
                        "positions",
                        dict(
                            row,
                            passed=True,
                            check="test",
                            latitude=0,
                            longitude=0,
                            decoded={"text": "Please skip this position text."},
                        ),
                    ),
                    ("calls", dict(row, status="audio", file="audio.mp3")),
                ],
                {"path": path.stem, "uid": path.stem},
            )
    listen_search.initialise(pg)
    for path in paths:
        listen_search.sync(pg, path)
    assert (
        pg.execute("select count(*) from radio.document where text @@@ 'batteries'").fetchone()[0]
        == 2
    )
    assert (
        pg.execute("select count(*) from radio.position where ST_X(geog::geometry)=0").fetchone()[0]
        == 2
    )
    assert pg.execute("select count(*) from radio.conversation_parts").fetchone() == (2,)
    assert pg.execute("select count(*) from radio.event_party").fetchone()[0] == 4
    assert (
        pg.execute("""select count(*) from radio.measurement m join radio.party p on m.party_id=p.id join radio.event e on e.id=m.event_id join radio.decoder d on e.decoder_id=d.id
       where p.value='002' and m.unit='K' and m.value=15 and e.level_db=-44 and e.sample_start=10 and e.bandwidth_hz=6000 and d.version='test-reader'""").fetchone()[
            0
        ]
        == 2
    )
    assert cli.main(args) == 0
    assert "written 0 skipped 4" in capsys.readouterr().out
    # Change the first source, simulate an interrupted copy and then retry.
    with listen_store.run(paths[0], {}) as (db, r), db:
        db.execute("delete from messages")
        db.execute("update calls set status='new'")
    old = listen_search._rows

    def broken(db, table):
        if table == "observations":
            raise ValueError("private marker")
        yield from old(db, table)

    with monkeypatch.context() as m:
        m.setattr(listen_search, "_rows", broken)
        assert cli.main(args) == 1
        assert "private marker" not in capsys.readouterr().err
    assert pg.execute("select count(*) from radio.document").fetchone()[0] == 4
    settings = tmp_path / "settings"
    settings.write_text(
        json.dumps(
            {
                "model": "text-embedding-3-large",
                "headers": {"Authorization": "Example"},
                "encoding": "cl100k_base",
                "address": "http://localhost",
                "dimensions": 1024,
                "price_per_million": "0.13",
                "tokens_per_day": 100,
            }
        )
    )
    settings.chmod(0o600)
    cmd = ["listen", "embed", "--dsn-file", str(dsn), "--settings", str(settings)]
    sent = []

    def respond(settings, values):
        assert settings["headers"] == {"Authorization": "Example"}
        # A second session can already see the reservation before the HTTP request.
        assert pg.execute("SELECT kind,tokens,dollars FROM radio.embedding_send").fetchone() == (
            "Message",
            6,
            Decimal("0.00000078"),
        )
        sent.extend(values)
        return [[1] + [0] * 1023 for _ in values]

    monkeypatch.setattr(listen_embed, "request", respond)
    assert cli.main([*cmd, "--prepare"]) == 0
    assert cli.main(cmd) == 0
    with pytest.raises(ValueError, match="viewer embedding settings"):
        listen_embed.validate(json.loads(settings.read_bytes()) | {"viewer": True})
    assert not sent
    original = settings.read_text()
    settings.write_text(json.dumps(dict(json.loads(original), tokens_per_day=1)))
    assert cli.main([*cmd, "--execute"]) == 0
    assert not sent
    assert pg.execute("select count(*) from radio.budget").fetchone()[0] == 0
    sequence = "SELECT last_value FROM radio.embedding_model_id_seq"
    allocated = pg.execute(sequence).fetchone()
    settings.write_text(original)
    for _ in range(2):
        assert cli.main([*cmd, "--execute"]) == 0
    assert pg.execute(sequence).fetchone() == allocated
    assert sent == ["Please remember the spare batteries."]
    assert pg.execute("select vector_dims(vec) from radio.embedding").fetchone() == (1024,)
    assert pg.execute("select count(*) from radio.embedding").fetchone()[0] == 1
    assert cli.main(args) == 0
    assert pg.execute("select count(*) from radio.position").fetchone()[0] == 1
    assert pg.execute("select count(*) from radio.call where status='new'").fetchone()[0] == 1
    paths[1].rename(tmp_path / "old")
    with listen_store.run(paths[1], {}):
        pass
    assert cli.main(args) == 0
    assert pg.execute("select count(*) from radio.document").fetchone()[0] == 0
    assert pg.execute("select count(*) from radio.conversation_parts").fetchone() == (1,)
    assert pg.execute("select count(*) from radio.signal_shape").fetchone()[0] == 1
    # Paid vectors survive a sync, including a period without a matching document.
    assert pg.execute(
        "SELECT count(*) FROM radio.embedding JOIN radio.embedding_send USING(model,text_hash)"
    ).fetchone() == (1,)
    for table in ("party", "event_party", "measurement"):
        assert pg.execute("select count(*) from radio." + table).fetchone()[0] == 0


def _clear_frame_capture(mode):
    if mode == "knx-rf":
        # Clear GroupValueRead and GroupValueWrite keep frame_hex.
        # KNX Data Secure (EN 50090-3-4, APCI 0x03F1) keeps link headers only.
        read = bytes.fromhex("94 1234 5678 e0 0000")
        write = bytes.fromhex("94 1234 5678 60 0080 00")
        secure = bytes.fromhex("94 1234 5678 e0 03f1 10 010203040506")
        waves = [
            srd.knx(block=read),
            srd.knx(block=write),
            srd.knx(block=secure),
            srd.knx(block=read + b"\x5a"),
            srd.knx(block=read, bad=True),
        ]
        return (
            512000,
            160000,
            [scene.resample(w, 524288, 512000) for w in waves],
            [
                bytes.fromhex("11 44 ff03 010203040506") + read,
                bytes.fromhex("12 44 ff03 010203040506") + write,
                None,
                None,
            ],
        )
    if mode == "zigbee-subghz":
        ack = bytes.fromhex("02 00 37")
        unsecured = bytes.fromhex("41 aa 37 3412 0200 0600 803f") + b"INVENTED"
        secured = bytes.fromhex("49 98 11 1234 5678 4200 0d 01020304 03") + bytes(12)
        rng = np.random.default_rng(4)
        waves = [
            srd.zigbee_burst(rng, 35000, 0x904E, checked=True, mac=mac, bad=bad)
            for mac, bad in ((ack, False), (unsecured, False), (secured, False), (ack, True))
        ]
        return 800000, 300000, waves, [ack, unsecured, None]
    if mode == "vdl2":
        address = bytes.fromhex("04007084 100040b5")
        ready = address + b"\x21"
        opaque = address + bytes.fromhex("00 10 07 00") + b"INVENTED"
        xid = address + bytes.fromhex("bf 82 80 0004 03 02 0000")
        ambiguous_app = _embedded("OHMAVEVTVA==")
        waves = [
            vdlreader.burst(ready, opaque, xid, ambiguous_app),
            vdlreader.burst(ready, bad_fcs=True),
        ]
        return vdlreader.RATE, 24000, waves, [ready, None, xid, None]
    if mode == "enocean":
        waves = [srd.erp1(), srd.erp1(legacy=True), srd.erp1(bad=True), srd.erp1(rorg=0x30)]
        return (
            500000,
            220000,
            waves,
            [
                bytes.fromhex("a5 10203040 01020304 80 a1"),
                bytes.fromhex("a5 10203040 01020304 00 4f"),
            ],
        )
    if mode == "lorawan":
        join_req = b"\x00" + bytes(range(8)) + bytes(range(8, 16)) + b"\x12\x34" + bytes(4)
        empty_data = bytes.fromhex("40 01 02 03 04 00 08 00 01 02 03 04")
        encrypted_data = bytes.fromhex("40 01 02 03 04 00 08 00 01 de ad be ef 01 02 03 04")
        waves = [
            lora.packet(list(body), 7, 125000, 52)
            for body in (join_req, empty_data, encrypted_data)
        ]
        return 250000, 160000, waves, [join_req, empty_data, None]
    if mode == "mode-s":
        addr = modes.AIRCRAFT[0]
        all_call = modes._acquisition(addr)
        # A non-zero PI overlay yields metadata only. AP replies and direct squitters keep frame_hex.
        pi_reply = modes._frame(all_call[:32], 17)
        ap_df4 = modes._frame(bits_of((4 << 27) | 0x98, 32), addr)
        ap_df20 = modes._frame(bits_of(((20 << 27) | 0x98) << 56, 88), addr)
        squitter = listen_modes.squitter(0, address=addr)
        bad = listen_modes.squitter(19 << 51, damaged=True)
        wave = listen_modes.traffic(all_call, pi_reply, ap_df4, ap_df20, squitter, bad)
        return (
            4_000_000,
            2_600_000,
            [wave],
            [
                np.packbits(all_call).tobytes(),
                None,
                np.packbits(ap_df4).tobytes(),
                np.packbits(ap_df20).tobytes(),
                np.packbits(squitter).tobytes(),
            ],
        )
    if mode == "uat":
        # Store corrected payload bytes, without RS parity, for every verified frame.
        waves = [
            uat.aircraft(fix=False, errors=5),
            ground_frame(FIS_B_FRAME, errors=4),
            uat.ground(),
            uat.ground(valid=False),
            uat.aircraft(kind=31, qualifier=7),
            uat.aircraft(errors=10),
        ]
        return (
            uat.RATE,
            2_500_000,
            waves,
            [
                b"\0\x01\x02\x03" + bytes(14),
                FIS_B_FRAME,
                ground_bytes(),
                ground_bytes(valid=False),
                bytes.fromhex("ff010203e000018000010519") + bytes(22),
            ],
        )
    if mode == "e9ca":
        pair = bytes(range(6))
        reply_wave = srd.homematic_ip(pair, reply=True)
        # Keep clear BidCoS ACK and clear Homematic IP reply; withhold encrypted Homematic IP body.
        waves = [
            _bidcos_ack(),
            srd.homematic_ip(pair),
            reply_wave,
            _bidcos_ack(bad=True),
        ]
        return (
            240_000,
            120_000,
            waves,
            [
                bytes.fromhex("0a 75d1af8bcd8864fbe580 d80a"),
                None,
                bytes.fromhex("0676532d0ae2047f8a"),
            ],
        )
    # Expected wire bytes from the seed-12 transmitter bits, including checks.
    # The 91-bit frame has five zero padding bits in the last octet.
    fsk_examples = {
        "fsk-24100": (24100, "38cfd99c1c083640a89615f99e0000ca"),
        "fsk-9600-crc8": (9600, "0e70d948cab224b31c6d2b1a4facd06d"),
        "manchester-15625-crc10": (15625, "70d948cab224b31c6d2b5540"),
        "manchester-16000-crc8": (16000, "4c70d948cab201"),
    }
    if mode in fsk_examples:
        baud, frame_hex = fsk_examples[mode]
        good = fsk_checks.packet(np.random.default_rng(12), baud)
        bad = fsk_checks.packet(np.random.default_rng(12), baud, bad=True)
        return fsk_checks.RATE, 100_000, [good, bad], [bytes.fromhex(frame_hex)]
    if mode == "qam-10000":
        body = np.random.default_rng(11).bytes(40)
        expected_wire = qam_packet.coded(body)[:40]
        waves = [
            qam_packet.frame(np.random.default_rng(11), data=40),
            qam_packet.frame(np.random.default_rng(11), data=40, qam=16),
            qam_packet.frame(np.random.default_rng(11), data=40, fault="parity"),
        ]
        return qam_packet.RATE, 12_500, waves, [expected_wire, body]
    if mode == "nxdn-data":
        service = bytes.fromhex("19 000102 0380 04700b")  # outbound CAC service information
        clear_pkt = narrow_voice.packet(short=True)
        scrambled_pkt = narrow_voice.packet(short=True, cipher=1)
        encrypted_pkt = narrow_voice.packet(short=True, cipher=2)
        # FACCH wire layout includes the 12-bit block check and octet padding.
        header = bytes.fromhex("38 00 20 00 15 00 17 00 01 18 8e30")
        scrambled_header = bytes.fromhex("38 00 20 00 15 00 17 40 01 18 04c0")
        blocks = bytes.fromhex("3911 3132333435363738 b1d0 3900 390376e6e7000000 1790")
        waves = [
            narrow_voice.cac([service], 2400, damage=False),
            narrow_voice.cac([service], 2400, damage=True),
            clear_pkt,
            scrambled_pkt,
            encrypted_pkt,
        ]
        return (
            48_000,
            20_000,
            waves,
            [
                b"\x07" + service.ljust(18, b"\0") + bytes.fromhex("04ffe0"),
                header,
                header + blocks,
                scrambled_header,
                scrambled_header + blocks,
                None,
            ],
        )
    if mode == "fusion-data":
        # VD2 frame 1 carries the invented source name. An isolated FICH without a
        # checked DCH is not enough. The retained DCH includes whitening and CRC.
        waves = [
            fusion.channel(fusion.frame(1, b"TEST      ", damage=bad)) for bad in (False, True)
        ]
        return 48_000, 20_000, waves, [bytes.fromhex("600f0200ec7e c7920275bc0f4cf0cf2fa9cd")]
    assert mode == "lora"
    aprs = b"<\xff\x01TEST>APRS:!0015.00S/00030.00E>invented"
    # SF5 does not identify a sync word; its PHY CRC still passes and D14(a) keeps frame_hex.
    sf5 = b"INVENTED"
    waves = [
        lora.packet(list(aprs), 7, 125000, 0x12),
        lora.packet(list(sf5), 5, 125000, 0x12),
    ]
    return 250000, 160000, waves, [aprs, sf5]


@pytest.mark.parametrize(
    "mode",
    [
        "knx-rf",
        "zigbee-subghz",
        "vdl2",
        "enocean",
        "lora",
        "lorawan",
        "mode-s",
        "uat",
        "e9ca",
        "fsk-24100",
        "fsk-9600-crc8",
        "manchester-15625-crc10",
        "manchester-16000-crc8",
        "qam-10000",
        "nxdn-data",
        "fusion-data",
    ],
)
def test_clear_frame_roundtrip(mode, postgres, tmp_path, monkeypatch, capsys):
    pg, dsn = postgres
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    if mode == "vdl2":
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    rate, width, waves, expected = _clear_frame_capture(mode)
    aviation = mode in ("mode-s", "uat")
    pad = rate // (1000 if aviation else 20)
    iq = np.concatenate([np.pad(w / (2 * np.abs(w).max()), pad) for w in waves])
    if aviation:
        # Keep the bursts short with a quiet floor so filter ringing in empty
        # samples does not look like additional preambles.
        iq += 0.001
    hz = 100_000_000
    scene.write_scene(tmp_path, "invented", iq.astype("c8"), hz, rate)
    voice = mode in ("nxdn-data", "fusion-data")
    reader = f"listen-{mode}" if voice else f"packet-{mode}"
    path = tmp_path / "results" / "harvest.db"
    args = [
        "--jobs",
        "1",
        "--worker-timeout",
        "20",
        "--channel",
        f"{hz}:{width}:{reader}",
        str(tmp_path / "invented.sigmf-meta"),
    ]
    summary = tmp_path / "summary"
    summary_cmd = ["harvest", "--data", str(summary), *args]
    if voice:
        assert cli.main(summary_cmd) == cli.USAGE
        assert "private channel output requires --retain" in capsys.readouterr().err
        assert not (summary / "harvest.db").exists()
    else:
        assert cli.main(summary_cmd) == 0
        with closing(sqlite3.connect(summary / "harvest.db")) as db:
            assert not db.execute("SELECT 1 FROM messages").fetchone()
            assert not db.execute("SELECT 1 FROM positions").fetchone()
            # Mode S overlays (PI and AP) yield rows but are not independent checks.
            if mode in ("vdl2", "mode-s", "uat"):
                checks = db.execute("SELECT sum(passed), sum(failed) FROM packet_checks").fetchone()
                assert checks == (2 if mode == "mode-s" else len(expected), 1)
    assert cli.main(["harvest", "--data", str(path.parent), *args, "--retain"]) == 0
    with closing(sqlite3.connect(path)) as db:
        local = db.execute(
            "SELECT passed, raw, json_extract(fields, '$.decoded.frame_hex') FROM messages ORDER BY utc"
        ).fetchall()
    assert cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]) == 0
    replica = pg.execute(
        "SELECT checked::text, raw FROM radio.event WHERE kind IN ('frame', 'message') ORDER BY t"
    ).fetchall()
    assert [passed for passed, _, _ in local] == [1] * len(expected)
    assert [check for check, _ in replica] == ["passed"] * len(expected)
    assert [raw for _, raw, _ in local] == [raw for _, raw in replica]
    assert [raw for _, raw, _ in local] == expected, "clear-frame retention differs"
    assert [raw_hex for _, _, raw_hex in local] == [
        raw.hex() if raw is not None else None for raw in expected
    ]


def test_partial_raw_replica(postgres, tmp_path):
    pg, dsn = postgres
    path = tmp_path / "raw-partial.db"
    row = {
        "mode": "ax25",
        "frequency_hz": 100000,
        "sample_offset": 4,
        "utc": "2025-01-01T00:00:00Z",
        "decoded": {"frame_hex": "00ab", "measurements": {"temperature": 12}},
    }
    with listen_store.run(path, {}) as (db, run):
        items = [
            ("messages", dict(row, passed=False, partial_decode={"reason": "check_failed"})),
            ("messages", dict(row, passed=True, check="test", decoded={"frame_hex": "00ab"})),
        ]
        listen_store.write(db, run, tmp_path, items)
    for _ in range(2):
        assert cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]) == 0
        assert pg.execute("""SELECT checked::text,encode(raw,'hex'),fields->'partial_decode'
            FROM radio.event ORDER BY checked::text""").fetchall() == [
            ("failed", "00ab", {"reason": "check_failed"}),
            ("passed", "00ab", None),
        ]
        for table in ("party", "event_party", "position", "document", "measurement"):
            assert pg.execute(f"SELECT count(*) FROM radio.{table}").fetchone() == (0,)


def test_partial_replica(postgres, tmp_path):
    pg, dsn = postgres
    path = tmp_path / "partial.db"
    args = ["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]
    payload = {"source": "invented", "latitude": 0, "longitude": 0, "text": "A?C"}
    outcomes = [
        ("check_failed", False),
        ("repeat_only", None),
        ("no_check", None),
        ("truncated", None),
    ]
    with listen_store.run(path, {}) as (db, run):
        for i, (reason, passed) in enumerate(outcomes):
            row = {
                "mode": "ax25",
                "frequency_hz": 100000,
                "sample_offset": i,
                "utc": "2025-01-01T00:00:00Z",
                "passed": passed,
                "partial_decode": {"reason": reason, "corrected": 0},
                "decoded": payload,
            }
            listen_store.write(db, run, tmp_path, [("messages", row)])
    for _ in range(2):
        assert cli.main(args) == 0
        assert pg.execute("""SELECT checked::text,fields->'partial_decode',fields->'decoded',
            fields->>'certainty' FROM radio.event ORDER BY sample_start""").fetchall() == [
            (
                "failed" if passed is False else "none",
                {"reason": reason, "corrected": 0},
                payload,
                "measured",
            )
            for reason, passed in outcomes
        ]
        for table in ("party", "event_party", "position", "document", "measurement"):
            assert pg.execute(f"SELECT count(*) FROM radio.{table}").fetchone() == (0,)


def test_radio_near_misses_stay_out_of_projections(postgres, tmp_path, monkeypatch):
    from airsweeper.harvest.events import packets
    from tests.test_packet_partials import MODES, capture, sample

    pg, dsn = postgres
    path = tmp_path / "near-misses.db"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    with listen_store.run(path, {}) as (db, run):
        for mode in MODES:
            iq, rate = sample(mode, monkeypatch)
            meta, channel = capture(iq, rate)
            events, _ = packets(meta, channel, f"packet-{mode}", True)
            [partial] = [event for event in events if "partial_decode" in event[1]]
            listen_store.write(db, run, tmp_path, [partial])
        [(text, raw)] = db.execute("SELECT count(text),count(raw) FROM messages").fetchall()
        # #1643 AC3: only the AX.25 clear frame_hex is kept in raw; text stays out.
        assert (text, raw) == (0, 1)
        assert [
            row[0] for row in db.execute("SELECT protocol FROM messages WHERE raw IS NOT NULL")
        ] == ["ax25"]
    assert cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]) == 0
    rows = pg.execute("""SELECT checked::text,kind::text,fields->'partial_decode'->>'reason',
        fields->>'certainty' FROM radio.event ORDER BY checked::text""").fetchall()
    assert rows == [("failed", "frame", "check_failed", "measured")] * 4 + [
        ("none", "frame", "repeat_only", "measured")
    ]
    for table in ("document", "party", "event_party", "position", "measurement"):
        assert pg.execute(f"SELECT count(*) FROM radio.{table}").fetchone() == (0,)


def test_sync_recording_replay(postgres, tmp_path, capsys):
    pg, dsn = postgres
    path = tmp_path / "calls.db"
    args = ["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]
    first, later = "2025-01-01T00:00:00Z", "2025-01-01T00:01:00Z"

    def add_message(db, run, utc, name):
        row = {
            "mode": "example",
            "utc": utc,
            "frequency_hz": 100000,
            "sample_offset": 10,
            "passed": True,
            "check": "test",
            "parties": [{"scheme": "sensor", "value": "example", "role": "device"}],
        }
        listen_store.insert(
            db, run, tmp_path, [("messages", row)], {"path": name, "uid": name, "seconds": 0.1}
        )

    with listen_store.run(path, {}) as (db, run):
        add_message(db, run, first, "original")
    assert cli.main(args) == 0
    capsys.readouterr()
    sequence = "SELECT last_value FROM radio.recording_id_seq"
    recordings = """SELECT id,path,radio,start,seconds,centre_hz,rate,stage,setup,xmin::text
        FROM radio.recording ORDER BY id"""
    parties = "SELECT id,first_t,last_t,xmin::text FROM radio.party WHERE scheme='sensor'"
    allocated = pg.execute(sequence).fetchone()[0]
    [recording] = pg.execute(recordings).fetchall()
    [party] = pg.execute(parties).fetchall()
    assert recording[1] == "original"
    assert party[1:3] == (datetime.fromisoformat(first), datetime.fromisoformat(first))

    assert cli.main(args) == 0
    assert "written 0 skipped 1" in capsys.readouterr().out
    assert pg.execute(sequence).fetchone()[0] == allocated, "no-op sync advanced recording_id_seq"
    assert pg.execute(recordings).fetchall() == [recording]
    assert pg.execute(parties).fetchall() == [party]

    pg.execute("""UPDATE radio.recording SET stage='example',setup='{"example":true}'""")
    with listen_store.run(path, {}) as (db, _), db:
        db.execute("UPDATE recording_identity SET location='moved'")
        db.execute(
            "UPDATE recordings SET radio='example',start=?,seconds=1.5,centre_hz=100000,rate=48000",
            (later,),
        )
    assert cli.main(args) == 0
    [updated] = pg.execute(recordings).fetchall()
    assert updated[:-1] == (
        recording[0],
        "moved",
        "example",
        datetime.fromisoformat(later),
        1.5,
        100000,
        48000,
        "example",
        {"example": True},
    )
    assert pg.execute(sequence).fetchone()[0] == allocated
    assert pg.execute(parties).fetchall() == [party]

    with listen_store.run(path, {}) as (db, run):
        add_message(db, run, later, "second")
    assert cli.main(args) == 0
    after = pg.execute(recordings).fetchall()
    assert after[0] == updated
    assert after[1][:2] == (allocated + 1, "second")
    [extended] = pg.execute(parties).fetchall()
    assert extended[:3] == (party[0], datetime.fromisoformat(first), datetime.fromisoformat(later))
    assert pg.execute("SELECT recording_id FROM radio.event ORDER BY t").fetchall() == [
        (recording[0],),
        (after[1][0],),
    ]

    assert cli.main(args) == 0
    assert pg.execute(sequence).fetchone()[0] == allocated + 1
    assert pg.execute(recordings).fetchall() == after
    assert pg.execute(parties).fetchall() == [extended]


def test_embedding_service_reservation_telemetry(
    postgres, tmp_path, local_otlp, service, monkeypatch
):
    import tiktoken

    # The real encoding loader can fetch a vocabulary. Counts for this proof
    # come from a small local stand-in; the database and sender are real.
    monkeypatch.setattr(
        tiktoken, "get_encoding", lambda _: SimpleNamespace(encode_ordinary=str.split)
    )
    receiver = local_otlp
    pg, dsn = postgres
    address, replies, requests = service
    config = tmp_path / "settings"
    config.write_text(
        json.dumps(
            {
                "address": address,
                "model": "example",
                "dimensions": 2,
                "price_per_million": "0.13",
                "tokens_per_day": 100,
                "headers": {"Example": MARKERS[3]},
            }
        )
    )
    config.chmod(0o600)
    args = ["listen", "embed", "--dsn-file", str(dsn), "--settings", str(config)]
    listen_search.initialise(pg)
    source = tmp_path / "source.db"
    rejection_classes = {}
    for i, (text, status) in enumerate(
        [
            ("Please bring the spare batteries.", 200),
            (f"Please bring the {MARKERS[1]} box.", 429),
            (f"Please bring the {MARKERS[1]} crate.", 503),
        ]
    ):
        with listen_store.run(source, {"data": True}) as (db, run):
            listen_store.write(
                db,
                run,
                tmp_path,
                [
                    (
                        "messages",
                        {
                            "mode": "pocsag",
                            "mhz": 100,
                            "utc": f"2025-01-01T00:00:0{i}Z",
                            "recording": "generated",
                            "passed": True,
                            "check": "test",
                            "text": text,
                        },
                    )
                ],
                {"path": "generated", "uid": "1" * 64},
            )
        listen_search.sync(pg, source)
        body = json.dumps(
            {"data": [{"index": 0, "embedding": [1, 0]}], "extra": MARKERS[2]}
        ).encode()
        replies.append((status, body))
        old_tokens = pg.execute("SELECT coalesce(sum(tokens),0) FROM radio.budget").fetchone()[0]
        receiver.clear()
        assert cli.main([*args, "--execute"]) == int(status != 200)
        tokens, dollars = pg.execute("SELECT sum(tokens),sum(dollars) FROM radio.budget").fetchone()
        points = metric_points(receiver, "radio.embedding.tokens.sent", "sum")
        assert [p.as_int for p in points] == [tokens - old_tokens], (
            "expected committed reservation tokens in OTLP"
        )
        shares = metric_points(receiver, "radio.embedding.budget.used", "gauge")
        assert {attributes(p)["radio.budget.period"]: p.as_double for p in shares} == {
            # PostgreSQL sums bigint into Decimal; OTLP ratios are doubles.
            "day": pytest.approx(float(tokens / 100)),
            "lifetime": pytest.approx(float(dollars / 10)),
        }
        points = metric_points(receiver, "http.client.request.duration", "histogram")
        (duration,) = [attributes(p) for p in points]
        logs, spans, _ = signals(receiver)
        (client,) = [attributes(span) for span in spans if span.kind == span.SPAN_KIND_CLIENT]
        for fields in (duration, client):
            assert fields["http.response.status_code"] == status
            assert fields.get("error.type") == (str(status) if status != 200 else None)
            assert "gen_ai.request.model" not in fields
        failures = [attributes(log) for log in logs if log.body.string_value == "failure"]
        if status == 200:
            assert not failures
        else:
            (failure,) = failures
            rejection_classes[status] = failure["exception.type"]
            assert failure["exception.message"] == "Operation failed"
            assert "listen_embed.py:" in failure["exception.stacktrace"]
            assert all(b"embedding request failed" not in body for _, body in receiver)
        assert requests[-1][1]["Example"] == MARKERS[3]
        assert json.loads(requests[-1][2])["input"] == [text]
        assert_no_payload(receiver, requests)
    # A reserved failure never sends again or spends twice.
    assert cli.main([*args, "--execute"]) == 0
    assert len(requests) == 3
    assert pg.execute("SELECT sum(tokens),sum(dollars) FROM radio.budget").fetchone() == (
        tokens,
        dollars,
    )
    assert rejection_classes == {429: "EmbeddingRejectedError", 503: "EmbeddingRejectedError"}, (
        "expected a safe exception class for both gateway refusals"
    )


def test_existing_empty_schema(postgres):
    pg, _ = postgres
    pg.execute("SET search_path=radio,public")
    pg.execute(listen_search._sql("search"), prepare=False)
    pg.execute(listen_search._sql("indexes"), prepare=False)
    for _ in range(2):
        listen_search.initialise(pg)
    assert pg.execute("select version from radio.search_version").fetchone() == (1,)


def test_prepare_upgrades_existing_embedding_indexes(postgres, tmp_path):
    pg, dsn = postgres
    listen_search.initialise(pg)
    pg.execute(listen_search._sql("indexes"), prepare=False)
    pg.execute("DROP INDEX radio.embedding_near_512, radio.embedding_near_768")
    existing = pg.execute("SELECT 'radio.event_uid'::regclass::oid").fetchone()
    args = [
        "listen",
        "embed",
        "--dsn-file",
        str(dsn),
        "--settings",
        str(tmp_path / "unused"),
        "--prepare",
    ]
    assert cli.main(args) == 0
    indexes = """SELECT indexname, indexdef FROM pg_indexes WHERE schemaname='radio'
        AND tablename='embedding' AND indexdef LIKE '%USING hnsw%'"""
    installed = dict(pg.execute(indexes).fetchall())
    for dims in (512, 768):
        definition = installed.get(f"embedding_near_{dims}", "")
        assert f"halfvec({dims})" in definition
        assert "halfvec_cosine_ops" in definition and f"vector_dims(vec) = {dims}" in definition
    assert "embedding_near" in installed
    assert cli.main(args) == 0
    assert pg.execute("SELECT 'radio.event_uid'::regclass::oid").fetchone() == existing
    assert dict(pg.execute(indexes).fetchall()) == installed


def test_embedding_endpoint():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    requests = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Example"], body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {"data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]}
                ).encode()
            )

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        server.timeout = 5
        worker = Thread(target=server.handle_request)
        worker.start()
        try:
            settings = {
                "address": f"http://127.0.0.1:{server.server_port}/v1",
                "model": "example",
                "dimensions": 2,
                "headers": {"Example": "ok"},
            }
            texts = ["Please remember the batteries.", "Please start the second test."]
            assert listen_embed.request(settings, texts) == [[1, 0], [0, 1]]
        finally:
            worker.join(timeout=8)
    assert requests == [
        ("/v1/embeddings", "ok", {"input": texts, "model": "example", "dimensions": 2})
    ]


def test_shared_source_repair(postgres, tmp_path):
    pg, dsn = postgres
    paths = [tmp_path / "one.db", tmp_path / "two.db"]
    args = ["listen", "sync", "--dsn-file", str(dsn)]
    for path in paths:
        args.extend(["--database", str(path)])
        with listen_store.run(path, {}) as (db, run):
            row = {
                "mode": "example",
                "utc": "2025-01-01T00:00:00Z",
                "frequency_hz": 100000,
                "sample_offset": 10,
                "passed": True,
                "check": "test",
                "decoded": {"text": path.stem},
            }
            listen_store.insert(db, run, tmp_path, [("messages", row)], {"path": "common"})
    assert cli.main(args) == 0
    assert pg.execute("select text from radio.document").fetchall() == [("two",)]
    with listen_store.run(paths[1], {}) as (db, _), db:
        db.execute("DELETE FROM messages")
    assert cli.main(args) == 0
    assert pg.execute("select text from radio.document").fetchall() == [("one",)]
    listen_search.initialise(pg)
    assert listen_search.sync(pg, paths[0]) == [1, 0, 0]


def test_signal_evidence(postgres, tmp_path):
    """An ordinary store keeps faint observations beside real signals, so the label must differ."""
    pg, _ = postgres
    path = tmp_path / "signals.db"
    examples = [
        ({"snr_db": 2.0}, None),
        ({}, None),
        ({"snr_db": 9.99999999}, None),
        ({"snr_db": 10.0}, "strong"),
        ({"snr_db": 2.0, "symbol_rate": 4800.0}, "structured"),
        ({"snr_db": 2.0, "mode": "made-up"}, "named"),
    ]
    with listen_store.run(path, {}) as (db, run):
        rows = [
            (
                "observations",
                {
                    "mode": "unknown",
                    "utc": "2025-01-01T00:00:00Z",
                    "frequency_hz": 100000,
                    "sample_offset": i,
                    **measured,
                },
            )
            for i, (measured, _) in enumerate(examples)
        ]
        listen_store.insert(db, run, tmp_path, rows, {"path": "common"})
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    assert pg.execute(
        """select s.evidence from radio.event e join radio.signal_shape s on s.event_id=e.id
        order by e.sample_start"""
    ).fetchall() == [(label,) for _, label in examples]
    # Faint ones are still counted as heard.
    assert pg.execute("select sum(events) from radio.activity_hour").fetchone() == (6,)


def test_position_columns(postgres, tmp_path):
    pg, _ = postgres
    path = tmp_path / "fix.db"
    with listen_store.run(path, {}) as (db, run):
        item = {
            "mode": "example",
            "utc": "2025-01-01T00:00:00Z",
            "frequency_hz": 100000,
            "latitude": 0,
            "longitude": 0,
            "passed": True,
            "check": "test",
            "decoded": {"altitude": 123, "speed": 45, "course": 270},
        }
        listen_store.insert(db, run, tmp_path, [("positions", item)], {"path": "common"})
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    assert pg.execute("select altitude_m,speed_kmh,course_deg from radio.position").fetchall() == [
        (123, 45, 270)
    ]


def test_dmr_colour(postgres, tmp_path):
    pg, _ = postgres
    path = tmp_path / "calls.db"
    examples = [
        ("DMR", "CC 1"),
        ("dmr", "CC 15"),
        ("DMR", "CC 16"),
        ("P25", "NAC 1"),
        ("NXDN", "RAN 1"),
        ("P25", "CC 2"),
    ]
    with listen_store.run(path, {}) as (db, run):
        calls = [
            (
                "calls",
                {
                    "mode": mode,
                    "code": code,
                    "utc": "2025-01-01T00:00:00Z",
                    "frequency_hz": 100000 + i,
                    "status": "audio",
                    "file": "audio.mp3",
                },
            )
            for i, (mode, code) in enumerate(examples)
        ]
        listen_store.insert(db, run, tmp_path, calls, {"path": "sample", "uid": "sample"})
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    assert pg.execute("select colour from radio.call order by colour").fetchall() == [
        (1,),
        (15,),
        (None,),
        (None,),
        (None,),
        (None,),
    ]


def test_embedding_scan_is_bounded(postgres, tmp_path, monkeypatch, capsys):
    """Only distinct, unreserved cache misses cross the database boundary in the initial scan."""
    import psycopg

    pg, _ = postgres
    listen_search.initialise(pg)
    path = tmp_path / "repeats.db"
    texts = [f"Please bring the {chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(131)]
    rows = [
        (
            "messages",
            {
                "mode": "example",
                "utc": "2025-01-01T00:00:00Z",
                "frequency_hz": 100000,
                "sample_offset": i,
                "passed": True,
                "check": "test",
                "decoded": {"text": text},
            },
        )
        for i, text in enumerate(texts * 3)
    ]
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, tmp_path, rows, {"path": "repeats"})
    listen_search.sync(pg, path)
    assert pg.execute("SELECT count(*) FROM radio.document").fetchone() == (393,)
    model = pg.execute(
        "INSERT INTO radio.embedding_model(name,dimensions) VALUES('sample',2) RETURNING id"
    ).fetchone()[0]
    pg.execute(
        """INSERT INTO radio.embedding SELECT text_hash,%s,'[1,0]'::halfvec
        FROM radio.document WHERE text=%s LIMIT 1""",
        (model, texts[0]),
    )
    pg.execute(
        """INSERT INTO radio.embedding_send SELECT %s,text_hash,'Message',4,0,now()
        FROM radio.document WHERE text=%s LIMIT 1""",
        (model, texts[1]),
    )
    # The first copy carries a position in a decoder field, the second is
    # protected and the third is clear. Eligibility belongs to a source.
    ids = [
        i
        for (i,) in pg.execute(
            "SELECT event_id FROM radio.document WHERE text=%s ORDER BY event_id", (texts[2],)
        )
    ]
    pg.execute(
        """UPDATE radio.event SET fields='{"decoded":{"position_format":"example"}}' WHERE id=%s""",
        (ids[0],),
    )
    pg.execute(
        """UPDATE radio.event SET fields='{"facts":{"protected":true}}' WHERE id=%s""", (ids[1],)
    )
    fetched = []
    sent = []
    fetch = psycopg.ServerCursor.fetchmany

    def observe(cur, size=0):
        batch = fetch(cur, size)
        fetched.append(len(batch))
        return batch

    def respond(settings, values):
        assert sum(fetched) <= len(sent) + 64, "read ahead of the current request"
        sent.extend(values)
        return [[0, 1] for _ in values]

    monkeypatch.setattr(psycopg.ServerCursor, "fetchmany", observe)
    monkeypatch.setattr(listen_embed, "request", respond)
    options = {
        "model": "sample",
        "dimensions": 2,
        "price_per_million": "0.13",
        "tokens_per_day": 10000,
        "address": "http://localhost",
    }
    listen_embed.embed(pg, options, False)
    assert "distinct 129 tokens" in capsys.readouterr().out
    assert not sent and sum(fetched) == 129 and max(fetched) <= 64
    # The final reread must still reject a quoted source that is no longer
    # safe. Another event with the same words cannot authorise that send.
    digest = hashlib.sha256(texts[2].encode()).digest()
    for event in ids[:2]:
        with pytest.raises(listen_embed.Refused, match="source changed"):
            listen_embed.send(pg, options, {digest: event})
    assert not sent
    fetched.clear()
    listen_embed.embed(pg, options, True)
    assert sorted(sent) == sorted(texts[2:]) and sum(fetched) == 129
    fetched.clear()
    listen_embed.embed(pg, options, True)
    assert sum(fetched) == 0 and len(sent) == 129


def test_mixed_mib_and_sib1_cells_keep_sib1_check():
    from airsweeper.listen_search import _broadcast_check

    fields = {
        "metadata_only": True,
        "decoder": "metadata-lte",
        "classification": "broadcast",
        "facts": {
            "transmitters": [
                {"pci": 1, "sib1": "no checked SIB1"},
                {"pci": 2, "plmn": "00101", "plmns": ["00101"], "tac": 3, "cell_id": 7},
            ]
        },
    }
    assert _broadcast_check("lte", fields) == "LTE PBCH CRC and SIB1 transport CRC"
    fields["decoder"] = "metadata-nr"
    assert _broadcast_check("nr", fields) == "NR PBCH CRC and SIB1 transport CRC"
    fields["facts"]["transmitters"] = [{"pci": 1, "sib1": "no checked SIB1"}]
    assert _broadcast_check("nr", fields) == "NR PBCH CRC"
    fields["decoder"] = "metadata-lte"
    assert _broadcast_check("lte", fields) == "LTE PBCH CRC"

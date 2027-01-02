"""Regression coverage for verified data dropped between readers and the viewer."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from starlette.testclient import TestClient

from airsweeper import listen_fields, listen_navtex, listen_search, listen_store
from airsweeper.harvest.events import packet_events
from airsweeper.sigmf import Meta
from airsweeper.synth import narrow_voice, trunking
from airsweeper.synth.base import fm
from airsweeper.synth.navtex import RATE, sequence
from airsweeper.viewer import content, create_app
from tests.test_clear_payload_readers import _ermes_batch
from tests.viewer.data import Recording, pictures
from tests.viewer.test_app import settings
from tests.viewer.test_export import Exports, table

pytest_plugins = [
    "tests.test_listen_search",
    "tests.viewer.test_edits",
    "tests.viewer.test_export",
]

HZ = 123_450_000
START = "2025-01-01T00:00:00Z"


def _packet_events(rows, decoder="packet-example"):
    meta = Meta("generated", "cf32_le", 48_000, HZ, 0, START, "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)],
        candidate=SimpleNamespace(centre_hz=HZ, width_hz=12_500),
        seconds=1.0,
    )
    return packet_events(meta, channel, decoder, True, rows)


def test_ac1_checked_measurements_and_protected_headers_stay_visible(monkeypatch):
    mode = "example-measurement"
    monkeypatch.setitem(listen_fields.MEASUREMENT_READERS, mode, "example_reader")
    rows = [
        (0.0, "CRC", {"type": "checked", "text": "invented clear text"}),
        (0.1, None, {"type": "measurement", "certainty": "measured"}),
        (
            0.2,
            "CRC",
            {
                "protected": True,
                "type": "link header only",
                "source": 7,
                "frame_hex": "0102",
                "body_hex": "0304",
                "text": "withheld text",
                "payload": "withheld payload",
            },
        ),
    ]
    visible = list(listen_fields._visible(mode, rows))
    assert visible[:2] == rows[:2]
    assert visible[2][:2] == rows[2][:2]
    protected = visible[2][2]
    assert protected["protected"] is True
    assert (protected["type"], protected["source"]) == ("link header only", 7)
    assert not {"frame_hex", "body_hex", "text", "payload"} & protected.keys()

    ((kind, item),) = _packet_events([rows[2]], "packet-wmbus")
    assert kind == "messages" and item["passed"] is True
    assert item["decoded"] == protected


@pytest.mark.parametrize(
    ("mode", "decoded"),
    [
        (
            "iridium",
            {
                "type": "iridium",
                "variant": "IRA",
                "certainty": "measured",
                "wire_check": "IRA BCH and parity",
                "sv_id": 1,
            },
        ),
        (
            "inmarsat-c",
            {
                "type": "inmarsat-c",
                "variant": "bulletin",
                "certainty": "measured",
                "wire_check": "Fletcher-16",
                "frame": 42,
            },
        ),
        (
            "sat-telemetry",
            {"type": "sat-telemetry", "certainty": "measured", "octets": 12},
        ),
    ],
)
def test_ac1_checked_weak_satellite_rows_reach_harvest(mode, decoded):
    visible = list(listen_fields._visible(mode, [(0.0, None, decoded)]))
    assert visible == [(0.0, None, decoded)]
    ((kind, item),) = _packet_events(visible, f"packet-{mode}")
    assert kind == "observations"
    assert item["facts"] == decoded
    assert item["timing"] == "measurement"


def _mpt_text() -> dict[str, Any]:
    head = (
        (1 << 47)
        | (3 << 40)
        | (21 << 27)
        | (1 << 26)
        | (1 << 23)
        | (1 << 22)
        | (1 << 20)
        | (4 << 13)
        | 23
    )
    text = "INVENTED MSG"
    payload = 0
    for char in text:
        payload = (payload << 7) | ord(char)
    payload <<= 3

    def word(info):
        return info << 16 | trunking.mpt_checks(info)

    lead = word((1 << 46) | (3 << 43) | (1 << 42) | (payload >> 46))
    body = word(payload & ((1 << 46) - 1))
    control = trunking.mpt_system_word(41)
    words = [control, word(head), lead, body]
    bits = np.concatenate([trunking.bits_of(value, 64) for value in words])
    tones = np.repeat(np.where(bits, 1200.0, 1800.0), 40)
    iq = fm(1500 * np.sin(2 * np.pi * np.cumsum(tones) / 48_000), 48_000)
    rows = [row for _, _, row in listen_fields.narrow(iq, 48_000, "mpt")]
    return next(row for row in rows if row.get("text") == text)


def _nxdn_text() -> dict[str, Any]:
    from airsweeper.listen import nxdn
    from airsweeper.synth import fourfsk

    payload = b"\x83\0INVENTED"
    bits = np.unpackbits(np.frombuffer(payload, np.uint8))
    check = fourfsk.crc(bits, 0x04C11DB7, 32, 0xFFFFFFFF)
    body = (payload + check.to_bytes(4)).ljust(16, b"\0")
    pad = 16 - len(payload) - 4
    header = bytes([0x38, 0, 32, 0, 21, 0, 23, 0, 1, pad << 3])
    blocks = [header, b"\x39\x11" + body[:8], b"\x39\0" + body[8:]]
    parts = []
    for block in blocks:
        burst = narrow_voice._frame(block, False, False)
        burst[-144:] = 0
        parts.append(burst)
    iq = narrow_voice._iq(np.concatenate(parts), 2400)
    from airsweeper.listen.sync import receive

    return next(row for _, row in nxdn.frames(receive(iq)) if row.get("text") == "INVENTED")


def _redsea_text(monkeypatch) -> dict[str, Any]:
    from airsweeper import listen_redsea

    record = {
        "stream": 0,
        "group": "2A",
        "pi": "0xC201",
        "programme_code": "0xC201",
        "radiotext": "INVENTED RADIOTEXT",
        "time_from_start": 0.05,
    }
    monkeypatch.setattr(listen_redsea, "run", lambda *args: json.dumps(record))
    rows = listen_redsea.read(np.zeros(480_000, dtype="c8"), 480_000, "rds2")
    return next(fields for _, _, fields in rows if fields.get("text") == "INVENTED RADIOTEXT")


def test_ac2_readers_emit_indexable_text(monkeypatch):
    assert _mpt_text()["encoding"] == "mpt1343-ascii"
    assert _nxdn_text()["encoding"] == "ascii"
    assert _redsea_text(monkeypatch)["certainty"] == "measured"


def test_ac2_reader_text_reaches_sqlite_and_search(world, tmp_path):
    decoded = [("mpt", _mpt_text()), ("nxdn", _nxdn_text())]
    rows = []
    for index, (mode, fields) in enumerate(decoded):
        rows.append(
            (
                "messages",
                {
                    "mode": mode,
                    "utc": f"2025-01-01T00:00:0{index}Z",
                    "frequency_hz": HZ,
                    "sample_offset": index,
                    "passed": True,
                    "check": "reader integrity check",
                    "decoded": fields,
                },
            )
        )
    path = tmp_path / "text.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, tmp_path, rows, {"path": "invented", "start": START})
        stored = [
            tuple(row)
            for row in db.execute("SELECT text FROM messages ORDER BY sample_offset").fetchall()
        ]
    assert stored == [("INVENTED MSG",), ("INVENTED",)]

    listen_search.sync(
        world.pg,
        path,
        owner=hashlib.sha256(b"owner text").hexdigest(),
        part="events",
        digest=hashlib.sha256(b"text").hexdigest(),
    )
    found = world.pg.execute(
        "SELECT text FROM radio.document WHERE part='message' ORDER BY text"
    ).fetchall()
    assert found == [("INVENTED",), ("INVENTED MSG",)]


def test_ac3_harvested_amateur_pictures_reach_refresh_and_api(world, tmp_path):
    ppm = b"P6\n2 1\n255\n" + b"\x13\x29\x61" * 2
    digest = hashlib.sha256(ppm).hexdigest()
    filename = digest + ".ppm"
    media = tmp_path / "pictures"
    media.mkdir(mode=0o700)
    (media / filename).write_bytes(ppm)
    capture = Recording("harvested-rasters", "EX-Picture", datetime(2025, 1, 1, tzinfo=UTC), HZ)
    raster = {"file": filename, "sha256": digest, "width_px": 2, "height_px": 1}
    modes = ("sstv", "feldhell", "atv-625-am", "datv-dvbs-125")
    for second, mode in enumerate(modes, 1):
        data = {"type": mode, **raster}
        if mode.startswith("datv-"):
            capture.add(
                "messages",
                mode,
                second,
                decoder="listen-" + mode,
                decoded=data,
                passed=True,
                check="MPEG-TS PAT and PMT CRC-32",
            )
        else:
            capture.add(
                "observations",
                mode,
                second,
                decoder="listen-" + mode,
                decoded={**data, "certainty": "measured"},
            )
    source = tmp_path / "pictures.db"
    with listen_store.run(source, {}) as (db, run):
        listen_store.insert(db, run, tmp_path, capture.rows, capture.source)
    listen_search.sync(
        world.pg,
        source,
        owner=hashlib.sha256(b"owner pictures").hexdigest(),
        part="events",
        digest=hashlib.sha256(b"pictures").hexdigest(),
    )
    pictures.catalogue(world.settings.edit_dsn, world.settings.read_dsn)

    root = "[viewer.roots.pictures]\nprefix='/invented/pictures'\nfolder='pictures'\n"
    with TestClient(
        create_app(settings(tmp_path, root, world.settings.read_dsn)), "http://localhost"
    ) as client:
        reply = client.get("/api/v1/pictures")
        assert reply.status_code == 200
        found = reply.json()["items"]
        assert {row["source"] for row in found} == {mode.upper() for mode in modes}
        for row in found:
            image = client.get(f"/api/v1/pictures/{row['recording']}/{row['key']}/image")
            assert image.status_code == 200


def test_ac4_privacy_evidence_is_visible_on_protected_rows():
    fields = {
        "decoded": {
            "privacy_evidence": "PI header",
            "access_restricted": True,
            "access_label": "invented access mark",
            "text": "withheld",
        }
    }
    assert content.shows(("privacy_evidence",), "PI header")
    assert content.shows(("access_restricted",), True)
    assert content.shows(("access_label",), "invented access mark")
    from airsweeper.viewer.export import _fields

    assert _fields(fields, True) == {
        "decoded": {k: fields["decoded"][k] for k in fields["decoded"] if k != "text"}
    }


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_ac4_export_redacts_only_items_that_change_later(exports: Exports, format_: str):
    items = exports.items(
        "e.kind='message' AND EXISTS(SELECT FROM radio.document d "
        "WHERE d.event_id=e.id AND d.part='message')"
    )[:2]
    made = exports.ask(format=format_, items=items)
    exports.claim()
    text = exports.finish(made)
    before = json.loads(text)["items"] if format_ == "json" else table(text)
    assert all(
        (row["texts"].get("message") if format_ == "json" else row["texts.message"])
        for row in before
    )
    exports.world.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (items[0]["key"],)
    )
    reply = exports.client.get(exports.show(made)["file"])
    assert reply.status_code == 200, reply.text
    after = json.loads(reply.content)["items"] if format_ == "json" else table(reply.text)
    assert len(after) == len(before)
    changed = next(row for row in after if row["key"] == items[0]["key"])
    unchanged = next(row for row in after if row["key"] == items[1]["key"])
    original = next(row for row in before if row["key"] == items[1]["key"])
    assert changed["encrypted"] in (True, "true")
    if format_ == "json":
        assert changed["texts"] == {} and changed["raw_hex"] is None
        assert changed["links"]["audio"] is None and changed["links"]["clips"] is None
    else:
        assert not changed["texts.message"] and not changed["raw_hex"]
        assert not changed["links.audio"] and not changed["links.clips"]
    assert unchanged == original
    assert len(reply.content) == exports.show(made)["bytes"]

    # A later change must preserve the first redaction and the file's size.
    exports.world.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (items[1]["key"],)
    )
    again = exports.client.get(exports.show(made)["file"])
    assert again.status_code == 200 and len(again.content) == len(reply.content)
    for row in before:
        text = row["texts"]["message"] if format_ == "json" else row["texts.message"]
        assert text not in again.text


def test_ac5_ermes_flushes_message_without_trailing_delimiter():
    local = (0x12345 << 4) | 8
    header = (local << 14) | (9 << 9) | (2 << 4) | 2
    message = [header >> 18, header & 0x3FFFF, 0x2A555]
    iq = _ermes_batch(0, addresses=[0x12345], messages=[message], trailing=False)
    from airsweeper import listen_ermes

    [(_, check, row)] = listen_ermes.read(iq, 50_000, "ermes")
    assert check == "ERMES BCH(30,18)"
    [found] = row["messages"]
    assert found["local_address"] == local and found["message_number"] == 9
    assert found["frame_hex"]


def test_ac5_navtex_reads_multi_minute_bulletin_and_frame():
    # The same independently framed SITOR-B layout as the short synthetic bulletin,
    # with enough invented body words to run for more than four minutes.
    bits = np.array(sequence(np.random.default_rng(4)), np.uint8).reshape(-1, 7)
    words = np.vstack((bits[20:46:2], np.tile(bits[46:54:2], (500, 1)), bits[54:70:2]))
    sent = np.empty((2 * len(words) + 4, 7), np.uint8)
    sent[:-4:2] = words
    sent[5::2] = words
    sent[1:5:2] = bits[1]
    sent[-4::2] = bits[0]
    # Six four-pair phasing breaks exceed the old one-minute allowance but
    # remain well inside the scaled ten-minute allowance.
    shift = np.arange(7)
    for group in range(6):
        direct = np.tile((0x66 >> shift) & 1, (4, 1))
        repeat = np.tile((0x0F >> shift) & 1, (4, 1))
        start = 50 + group * 100
        stream = np.empty((len(sent) + 8, 7), np.uint8)
        stream[::2] = np.insert(sent[::2], start, direct, axis=0)
        stream[1::2] = np.insert(sent[1::2], start + 2, repeat, axis=0)
        sent = stream
    tones = np.where(np.repeat(np.vstack((bits[:20], sent)), RATE // 100), -85.0, 85.0)
    iq = fm(tones, RATE)
    rows = list(listen_navtex.read(iq, RATE, "navtex", owned=(0, 20 * RATE)))
    [(_, check, fields)] = rows
    assert check == listen_navtex.CHECK
    assert 250 < fields["duration_s"] < 300
    assert len(fields["text"]) > 1000
    frame = bytes.fromhex(fields["frame_hex"])
    assert frame.startswith(bytes.fromhex("63 1d 63 1d 5c"))
    assert len(frame) > 1000

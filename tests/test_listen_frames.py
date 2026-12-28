"""Control filters from invented worker files, without a database server."""

import json
import sqlite3
from contextlib import closing
from importlib.resources import files

import numpy as np
import pytest

from airsweeper import listen_search
from airsweeper.listen import p25
from airsweeper.listen.sync import receive
from airsweeper.listen_frames import frame_columns
from airsweeper.synth import trunking


@pytest.mark.parametrize("version", [1, 2])
def test_worker_frame_keeps_reader_detail(tmp_path, version):
    iq = trunking.make_p25_control(np.random.default_rng(4), 0.5)
    block = next(data for _, data in p25.frames(receive(iq)) if data.get("opcode") == 58)
    fields = dict(block) if version == 1 else {"decoded": block, "sample_offset": 12}
    path = tmp_path / "listen.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(files("airsweeper").joinpath("listen_store.sql").read_text())
        if version == 2:
            db.executescript(files("airsweeper").joinpath("listen_observations.sql").read_text())
        db.execute("INSERT INTO runs(program,version,settings) VALUES('fixture','test','{}')")
        db.execute("INSERT INTO recordings(path) VALUES('fixture')")
        db.execute(
            """INSERT INTO messages(event_key,run,recording,utc,frequency_hz,protocol,
               frame_type,check_kind,passed,encrypted,fields,raw,decoder,version)
               VALUES(?,1,1,'2025-01-01T00:00:00Z',440000000,'p25-data',
                      'tsbk','crc',1,0,?,?,'fixture','test')""",
            ("a" * 64, json.dumps(fields), bytes.fromhex(block["frame_hex"])),
        )
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        (row,) = listen_search._rows(db, "messages")
    assert row[6] == "frame"
    body, detail = map(json.loads, row[10:12])
    assert frame_columns(body["frame_type"], detail) == (None, None, 58, 0, False, None)
    # listen_metadata.normalise also exposes nested parties for the identity loader.
    assert detail == {**fields, "parties": block["parties"]}
    assert body["raw"] == block["frame_hex"]


def test_decoded_precedence_and_null_fallback():
    fields = {
        "slot": "2",
        "colour": 13,
        "opcode": 1,
        "service": "registration",
        "decoded": {"slot": None, "colour": 0, "opcode": "3", "manufacturer": "0"},
    }
    assert frame_columns("tsbk", fields) == (2, 0, 3, 0, True, "registration")


@pytest.mark.parametrize(
    ("kind", "fields", "expected"),
    [
        ("GTC", {}, True),
        ("tsbk", {"opcode": 0, "manufacturer": 1}, False),
        ("tsbk", {"opcode": 0, "manufacturer": 0}, True),
        (None, {"grant": 0}, True),
        (None, {"decoded": {"grants": [{"channel": 1}]}}, True),
        ("channel grant", {}, True),
        (None, {"service": "voice GRANT"}, True),
        (None, {"message": "grant-reply"}, True),
        (None, {"grant": None, "service": "granted"}, False),
    ],
)
def test_trunked_activity(kind, fields, expected):
    assert frame_columns(kind, fields).grant is expected


def test_non_numeric_or_unrepresentable_codes_stay_in_json_only():
    fields = {"slot": True, "colour": 1.2, "opcode": -1, "manufacturer": "32768", "service": [1]}
    before = json.dumps(fields)
    assert frame_columns(None, fields) == (None, None, None, None, False, None)
    assert json.dumps(fields) == before
    with pytest.raises(TypeError, match="decoded fields"):
        frame_columns(None, {"decoded": []})

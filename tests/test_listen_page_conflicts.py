"""Invented readings of a pager slot in overlapping cuts."""

import csv
import json
from contextlib import closing

import pytest

from airsweeper import cli, listen_paging, listen_search, listen_store


def page(tick, hz, address, text, repairs, *, speed=1200, source="one"):
    return {
        "recording": source,
        "mode": "pocsag",
        "frequency_hz": hz,
        "utc": f"2025-01-01T00:00:00.{tick:06}Z",
        "sample_offset": tick,
        "passed": True,
        "check": "BCH and parity",
        "decoded": {
            "speed": speed,
            "time_basis": "address",
            "address": address,
            "function": 3,
            "text": text,
            "corrected_bits": repairs,
        },
    }


def project(tmp_path, pages):
    db = tmp_path / "listen.db"
    (tmp_path / "messages.jsonl").write_text("".join(json.dumps(p) + "\n" for p in pages))
    assert cli.main(["listen", "import", "--database", str(db), str(tmp_path), "--save-data"]) == 0
    with closing(listen_store._open(db, read_only=True)) as conn:
        rows = list(listen_search._rows(conn, "messages"))
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == len(pages)
    return {
        json.loads(r[11])["sample_offset"]: (json.loads(r[10]), json.loads(r[11])) for r in rows
    }


def test_prefer_fewer_repairs_across_tunings_without_voting(tmp_path):
    rows = project(
        tmp_path,
        [
            page(5001, 440004000, 8, "pear", 2),
            page(5004, 440001000, 8, "pear", 1),
            page(4999, 440000000, 8, "plum", 0),
            page(5008, 440012500, 9, "tree", 2),
            page(5009, 440000000, 9, "tree", 2, speed=512),
            page(5010, 440000000, 9, "tree", 2, source="two"),
            page(18500, 440000000, 9, "tree", 2),
        ],
    )
    assert rows[4999][0]["text"] == "plum"
    assert rows[4999][1]["decoded"]["certainty"] == "preferred"
    for at in (5001, 5004):
        doc, fields = rows[at]
        assert doc["text"] is None
        assert fields["decoded"]["text"] == "pear"
        assert fields["decoded"]["certainty"] == "alternative"
    for at in (5008, 5009, 5010, 18500):
        assert rows[at][0]["text"] == "tree" and "certainty" not in rows[at][1]["decoded"]
    out = tmp_path / "text"
    assert (
        cli.main(
            [
                "listen",
                "query",
                "--database",
                str(tmp_path / "listen.db"),
                "--words",
                "pear",
                "--output",
                str(out),
            ]
        )
        == 0
    )
    assert not out.read_text()


@pytest.mark.parametrize("option", ["--words", "--text"])
def test_query_respects_the_stored_clock_decision(tmp_path, option):
    # The first copy takes the 4 ms reading into a different slot from
    # the clean reading. The original decoder saw both on the same tuning.
    copy = page(0, 440001000, 8, "pear", 2)
    weak = page(4000, 440000000, 8, "pear", 2)
    clean = page(6000, 440000000, 8, "plum", 0)
    weak["decoded"]["certainty"] = "alternative"
    clean["decoded"]["certainty"] = "preferred"
    rows = project(tmp_path, [copy, weak, clean])
    assert rows[4000][0]["text"] is None and not rows[4000][1].get("parties")
    assert rows[6000][0]["text"] == "plum"
    args = ["listen", "query", "--database", str(tmp_path / "listen.db"), option, "pear"]
    out = tmp_path / "filtered"
    assert cli.main([*args, "--mhz", "440", "--output", str(out)]) == 0
    assert not out.read_text()
    # No chain across 6 ms. The other tuning has no decision against it.
    out = tmp_path / "all"
    assert cli.main([*args, "--limit", "1", "--output", str(out)]) == 0
    assert json.loads(out.read_text())["sample_offset"] == 0


def test_query_and_replica_use_the_same_pager_decision(tmp_path):
    alone = page(0, 440000000, 8, "pear", 2)
    alone["decoded"]["certainty"] = "alternative"
    reconsidered = page(20000, 440000000, 8, "pear", 1)
    reconsidered["decoded"]["certainty"] = "alternative"
    rival = page(21000, 440002000, 8, "plum", 2)
    rival["decoded"]["certainty"] = "preferred"
    rows = project(tmp_path, [alone, reconsidered, rival])
    args = ["listen", "query", "--database", str(tmp_path / "listen.db"), "--format", "csv"]
    out = tmp_path / "all"
    assert cli.main([*args, "--output", str(out)]) == 0
    with out.open() as stream:
        found = list(csv.DictReader(stream))
    assert [r["text"] for r in found] == ["", "pear", ""]
    for r in found:
        fields = json.loads(r["fields"])
        doc, replica = rows[fields["sample_offset"]]
        assert r["text"] == (doc["text"] or "")
        assert fields["decoded"] == replica["decoded"]
        assert fields.get("parties") == replica.get("parties")
    assert rows[0][1]["decoded"]["text"] == "pear"
    assert rows[20000][1]["decoded"]["certainty"] == "preferred"
    assert rows[21000][1]["decoded"]["certainty"] == "alternative"


def test_import_also_honours_certainty_in_flat_reports(tmp_path):
    weak = page(1000, 440000000, 8, "pear", 2)
    weak.update(weak.pop("decoded"), certainty="alternative")
    rival = page(22000, 440000000, 8, "pear", 2)
    rival.update(rival.pop("decoded"), certainty="preferred")
    rows = project(tmp_path, [weak, rival, page(23000, 440001000, 8, "plum", 0)])
    doc, fields = rows[1000]
    assert doc["text"] is None and not fields.get("parties")
    assert fields["text"] == "pear" and fields["certainty"] == "alternative"
    assert rows[22000][1]["certainty"] == "alternative"
    assert rows[23000][1]["decoded"]["certainty"] == "preferred"
    args = ["listen", "query", "--database", str(tmp_path / "listen.db")]
    out = tmp_path / "match"
    assert cli.main([*args, "--words", "pear", "--output", str(out)]) == 0
    assert not out.read_text()


def test_other_carrier_cannot_split_a_slot(tmp_path):
    rows = project(
        tmp_path,
        [
            page(0, 450000000, 7, "tree", 0),
            page(4000, 440000000, 8, "pear", 2),
            page(6000, 440000000, 8, "plum", 0),
        ],
    )
    assert "certainty" not in rows[0][1]["decoded"]
    assert rows[4000][0]["text"] is None
    assert rows[4000][1]["decoded"]["certainty"] == "alternative"
    assert rows[6000][1]["decoded"]["certainty"] == "preferred"
    out = tmp_path / "filtered"
    args = ["listen", "query", "--database", str(tmp_path / "listen.db"), "--mhz", "440"]
    assert cli.main([*args, "--words", "pear", "--output", str(out)]) == 0
    assert not out.read_text()


def test_nearby_readings_cannot_chain_across_carriers_or_slots(tmp_path):
    rows = project(
        tmp_path,
        [
            page(0, 439995000, 7, "tree", 0),
            page(20000, 440000000, 8, "pear", 2),
            page(24000, 440005000, 8, "plum", 1),
            page(25000, 440009000, 9, "lime", 0),
            page(26000, 440000000, 8, "kiwi", 0),
        ],
    )
    assert rows[20000][1]["decoded"]["certainty"] == "alternative"
    assert rows[24000][1]["decoded"]["certainty"] == "preferred"
    for at in (0, 25000, 26000):
        assert "certainty" not in rows[at][1]["decoded"]


def test_disputed_addresses_are_visible_without_confirmed_parties(tmp_path):
    failed = page(75000, 440000000, 17, None, 1)
    failed.update(passed=False, check=None)
    rows = project(
        tmp_path,
        [
            page(10000, 440000000, 9, "", 2),
            page(10004, 440000000, 10, "", 2),
            page(30000, 440000000, 11, "apple", 1),
            page(30004, 440000000, 12, "berry", None),
            failed,
        ],
    )
    for _, fields in rows.values():
        assert not fields.get("parties")
    assert [rows[t][1]["decoded"]["address"] for t in (10000, 10004)] == [9, 10]
    for t in (10000, 10004, 30000, 30004):
        assert rows[t][1]["decoded"]["certainty"] == "disputed"


def test_competing_clocks_keep_the_checked_alternative():
    first = dict(page(0, 0, 3, "purple", 2)["decoded"], at=0.1)
    second = dict(first, at=0.101, text="orange", corrected_bits=1)
    choices = list(listen_paging._combine([[first], [second]], "pocsag"))
    assert {v["text"]: v["certainty"] for v in choices} == {
        "purple": "alternative",
        "orange": "preferred",
    }

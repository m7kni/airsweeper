"""Invented stations with two checked fixes each, for API and browser checks."""

from datetime import UTC, datetime
from pathlib import Path

import psycopg

from airsweeper import listen_search, listen_store
from airsweeper.listen import fusion
from airsweeper.listen.bank import RATE
from airsweeper.listen.recordings import Cut
from airsweeper.synth.fusion import channel, frame
from tests.viewer import data

START = datetime(2025, 4, 1, tzinfo=UTC)
RECEIVER = "EX-Attribution-Receiver"
HANDSET = "EX-Position-Radio"
FUSION = "EX-FUSION"
DMR = {"scheme": "dmr-radio", "role": "sender", "value": HANDSET}
IP = {"scheme": "ip", "role": "sender", "value": "192.0.2.24"}


def lrrp(rec: data.Recording, second: int, parties: list[dict], **decoded) -> None:
    rec.add(
        "positions", "dmr-lrrp", second, passed=True, check="example",
        decoded={"parties": parties, **decoded}, latitude=0.01, longitude=second / 1000,
    )  # fmt: skip


def recording() -> data.Recording:
    rec = data.Recording("position-attribution", RECEIVER, START, data.TRUNKED)
    lrrp(rec, 10, [DMR, IP], vertical_speed_ms=-1.5, altitude_accuracy_m=4)
    lrrp(rec, 20, [IP, DMR], vertical_speed_ms=0, altitude_accuracy_m=0)

    def tx(minutes: bytes):
        gps = b'\x01"b\0\0' + minutes + bytes((118, 88, 64)) + b"\0\0\0\0\x03"
        gps += bytes([sum(gps) % 256])
        return [
            frame(0, b"GROUP     " + FUSION.encode().ljust(10) + b" " * 20, kind=0),
            frame(0, b"GROUP     "),
            *[frame(i, b" " * 10) for i in range(1, 6)],
            frame(6, gps[:10]),
            frame(7, gps[10:]),
        ]

    iq = channel(*tx(b"000P60"), *tx(b"000Q20"))
    cut = Cut(Path("invented.iq"), START, RATE, data.TRUNKED, RATE, "cf32_le", 1, 0, None, ())
    batch = fusion.read(iq, cut, data.TRUNKED)
    rec.rows.extend(("messages", row) for row in batch.messages)
    rec.rows.extend(
        ("positions", {**row, "passed": True, "check": "YSF GPS sum"}) for row in batch.positions
    )
    return rec


def load(pg: psycopg.Connection, folder: Path) -> None:
    rec = recording()
    path = folder / "position-attribution.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, rec.rows, rec.source)
    listen_search.sync(pg, path)

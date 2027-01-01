"""Synthetic regressions for privacy decisions that must not destroy clear evidence."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from airsweeper import listen_store
from airsweeper.harvest import decode, media_set, parse, store
from airsweeper.harvest.media_set import Item
from airsweeper.sigmf import Meta
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.viewer.media.hidden import Heard, hidden
from tests.helpers import record

CENTRE = 200_000_000
ACTIVE = CENTRE + 31_000
RATE = 48_000
START = "2026-01-01T00:00:00Z"


def _harvest_with_metadata(tmp_path: Path, monkeypatch, *, fail: bool) -> None:
    placements = [Placement(generators()["pocsag"], ACTIVE, 24)]
    if not fail:
        placements.append(Placement(generators()["wfm"], CENTRE, 28))
    meta, reader = record(
        tmp_path,
        placements,
        seconds=1.25,
        centre_hz=CENTRE,
        rate_hz=500_000,
    )
    reader.close()
    if fail:

        def broken(*args):
            raise ValueError("invented reader failure")

        monkeypatch.setattr(decode.broadcast, "read", broken)
    requests = parse(
        [
            f"{CENTRE}:180000:{'metadata-wfm' if fail else 'broadcast-fm'}",
            f"{CENTRE}:180000:observe",
            f"{ACTIVE}:15000:packet-pocsag",
        ]
    )
    output = tmp_path / "result"
    with store.connect(output, {}) as (db, run):
        work = store.claim(
            db,
            (tmp_path / meta.file).with_suffix(".sigmf-meta"),
            requests,
            0,
            False,
            False,
            output,
            True,
            False,
        )
        assert work is not None
        result = decode.scan(work, None)
        assert bool(result[1]) is fail
        clear = result[0][requests[1], 0]
        packet = result[0][requests[2], 0]
        assert packet.output, "the metadata reader withdrew the clear reader's observations"
        assert clear.cuts and packet.cuts, "the metadata reader withdrew clear IQ cuts"
        store.finish(db, run, work, *result)
        assert (
            db.execute(
                "SELECT count(*) FROM intervals WHERE (hz=? AND width=?) OR (hz=? AND width=?)",
                (CENTRE, 180_000, ACTIVE, 15_000),
            ).fetchone()[0]
            == 2
        )
        ranges = db.execute("SELECT first,stop FROM metadata_only").fetchall()
        assert bool(ranges) is not fail
        assert all(0 <= first < stop <= meta.samples for first, stop in ranges)


def test_scope_metadata_reader_preserves_overlapping_clear_reader(
    tmp_path: Path, monkeypatch
) -> None:
    _harvest_with_metadata(tmp_path, monkeypatch, fail=False)


def test_scope_failed_metadata_reader_preserves_clear_reader(tmp_path: Path, monkeypatch) -> None:
    _harvest_with_metadata(tmp_path, monkeypatch, fail=True)


def test_scope_media_withholding_is_frequency_and_time_bounded() -> None:
    rate = 1_000
    meta = Meta(
        "invented",
        "cf32_le",
        rate,
        CENTRE,
        10_000,
        START,
        "invented.sigmf-data",
        usable_hz=100_000,
    )
    source = SimpleNamespace(meta=meta)
    when = datetime(2026, 1, 1, tzinfo=UTC)

    def item(kind, protocol, hz, first, seconds, encrypted=False) -> Item:
        return Item(kind, protocol, hz, first, when, seconds, encrypted, "", True)

    items = [
        item("observation", "wfm", CENTRE, 2_000, 1.0),
        item("observation", "example", CENTRE + 50_000, 2_000, 1.0),
        item("call", "dmr", CENTRE, 4_000, 0.0, True),
        item("observation", "example", CENTRE + 50_000, 4_000, 0.0),
        item("observation", "example", CENTRE, 8_000, 0.0),
    ]
    cuts, skips = media_set._cuts(source, items, [(2_000, 3_000)])
    assert list(cuts) == [(2_000, 3_000), (3_950, 4_050), (7_950, 8_050)]
    assert skips["observation", "wfm", CENTRE, "metadata only"] == 1
    assert skips["call", "dmr", CENTRE, "encrypted"] == 1


def test_scope_opposite_dmr_slots_are_not_twins() -> None:
    secret = Heard(1, CENTRE, 10, 20, True, "1", "one", "group")
    clear = Heard(2, CENTRE, 10, 20, False, "2", "one", "group")
    assert hidden([secret, clear], CENTRE) == ([], {1})


def _call(recording: str, encrypted: bool) -> tuple[str, dict]:
    return "calls", {
        "mode": "dmr",
        "frequency_hz": CENTRE,
        "sample_offset": 0,
        "utc": START,
        "seconds": 2,
        "slot": 1,
        "source": "one",
        "destination": "group",
        "event_index": 0,
        "encrypted": encrypted,
        "status": "encrypted-skip" if encrypted else "audio",
        "file": "" if encrypted else "clear.mp3",
    }


def _recording(tmp_path: Path, name: str) -> dict:
    return {
        "path": str(tmp_path / f"{name}.sigmf-data"),
        "radio": name,
        "start": START,
        "hz": CENTRE,
        "fs": RATE,
        "samples": 2 * RATE,
    }


def test_scope_clear_copy_audio_survives_restriction_and_reload(tmp_path: Path) -> None:
    path = tmp_path / "listen.db"
    clear_recording = _recording(tmp_path, "clear")
    noisy_recording = _recording(tmp_path, "noisy")
    with listen_store.run(path, {}) as (db, run):
        listen_store.replace(
            db,
            run,
            tmp_path,
            [_call("clear", False)],
            clear_recording,
            frequency_hz=CENTRE,
            decoder="listen-dmr",
            generation=1,
        )
        listen_store.replace(
            db,
            run,
            tmp_path,
            [_call("noisy", True)],
            noisy_recording,
            frequency_hz=CENTRE,
            decoder="listen-dmr",
            generation=1,
        )

    def clear_state(db: sqlite3.Connection) -> tuple:
        return db.execute(
            """SELECT c.encrypted,c.status,c.mp3,o.encrypted,o.available,o.restricted
            FROM calls c JOIN call_observations o ON o.call=c.id
            JOIN recordings r ON r.id=c.recording WHERE r.radio='clear'"""
        ).fetchone()

    expected_audio = str(tmp_path / "clear.mp3")
    with closing(sqlite3.connect(path)) as db:
        assert clear_state(db) == (1, "encrypted-skip", expected_audio, 0, 1, 1)

    # Reload the verified clear observation after the noisy copy has gone. The
    # original observation, not the last derived decision, restores publication.
    with listen_store.run(path, {}) as (db, run):
        db.execute("DELETE FROM calls WHERE recording=?", (2,))
        listen_store.replace(
            db,
            run,
            tmp_path,
            [_call("clear", False)],
            clear_recording,
            frequency_hz=CENTRE,
            decoder="listen-dmr",
            generation=2,
        )
    with closing(sqlite3.connect(path)) as db:
        assert clear_state(db) == (0, "audio", expected_audio, 0, 1, 0)

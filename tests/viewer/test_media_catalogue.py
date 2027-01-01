"""Clip sets in the documented format, made here from invented signals, and the catalogue of them."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import shutil
import sqlite3
import struct
import zlib
from collections.abc import Callable
from compression import zstd
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from airsweeper import listen_search, listen_store
from airsweeper.config import load as load_config
from airsweeper.harvest import move_schema
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media import catalogue
from airsweeper.viewer.refresh import media
from airsweeper.viewer.settings import resolve
from tests.viewer import data
from tests.viewer.test_edits import World, digest, world
from tests.viewer.test_refresh import on, running, soon

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["running", "world"]

PLAN, NEXT_PLAN = digest("invented plan"), digest("invented next plan")
START = datetime(2025, 1, 1, 10, tzinfo=UTC)
CENTRE, RATE = 150_000_000, 96_000
LENGTH = 60 * RATE
BUSY, FAINT, SECRET, WIDE = (CENTRE + step * 12_500 for step in (-3, -2, 1, 3))

INDEX = """
create table info(key text primary key, value text) without rowid;
create table clip(key text primary key, centre_hz integer, flat_width_hz real, rate_hz integer, samples integer,
 source_first integer, source_samples integer, start_utc text, seconds real, scale real, bytes integer, sha256 text,
 items integer, best_snr_db real, why text) without rowid;
create table clip_item(event_key text, clip text references clip, kind text, protocol text, frequency_hz integer,
 sample_offset integer, first integer, samples integer, primary key(event_key,clip)) without rowid;
create table skipped(kind text, protocol text, frequency_hz integer, reason text, items integer);
"""


@dataclass
class Made:
    """One clip: seconds of the recording, its place and what it was cut for."""

    start: float
    seconds: float
    centre: int = CENTRE
    width: float = 12_000.0
    rate: int = 16_000
    protocol: str = "example"
    kept: list[list[int]] | None = None
    key: str = ""

    def write(self, folder: Path) -> tuple[tuple, dict[str, str]]:
        count = round(self.seconds * self.rate)
        frames, places, size = [], [], 0
        for first in range(0, count, self.rate):
            tone = b"".join(
                struct.pack("<hh", round(900 * math.cos(n / 5)), round(900 * math.sin(n / 5)))
                for n in range(first, min(count, first + self.rate))
            )
            frames.append(zstd.compress(tone))
            places.append(size)
            size += len(frames[-1])
        body = b"".join(frames)
        first = round(self.start * RATE)
        self.key = digest(f"{first} {self.centre} {self.width} {self.seconds}")
        when = (START + timedelta(seconds=self.start)).isoformat()
        kept = {} if self.kept is None else {"airsweeper:kept_samples": self.kept}
        side = {
            "global": {
                "core:datatype": "ci16_le",
                "core:sample_rate": self.rate,
                "core:version": "1.2.0",
                "airsweeper:scale": 900.0,
                "airsweeper:frames": places,
                **kept,
            },
            "captures": [
                {"core:sample_start": 0, "core:frequency": self.centre, "core:datetime": when}
            ],
            "annotations": [],
        }
        text = json.dumps(side).encode()
        names = {f"clips/{self.key}.sigmf-data.zst": body, f"clips/{self.key}.sigmf-meta": text}
        for name, content in names.items():
            (folder / name).write_bytes(content)
        row = (
            *(self.key, self.centre, self.width, self.rate, count, first),
            *(round(self.seconds * RATE), when, self.seconds, 900.0, len(body)),
            *(hashlib.sha256(body).hexdigest(), 1, 12.0, "message"),
        )
        return row, {name: hashlib.sha256(text).hexdigest() for name, text in names.items()}


@dataclass
class Shelf:
    """The folder with the sets, and the search copy that belongs to it."""

    world: World
    root: Path
    keys: dict[str, str] = field(default_factory=dict)
    digests: list[str] | None = None
    beside: tuple = ()  # more values after those of a tile that the format names

    def place(self, ordinal: int = 1, attempt: int = 1, plan: str = PLAN) -> Path:
        return self.root / plan / str(ordinal) / str(attempt)

    def write(
        self,
        clips: list[Made],
        ordinal: int = 1,
        attempt: int = 1,
        *,
        plan: str = PLAN,
        skipped: tuple[tuple, ...] = (),
        info: dict[str, Any] | None = None,
        spoil: Callable[[sqlite3.Connection], object] = lambda db: None,
    ) -> Path:
        """Write a set as its maker does: under another name first, with the manifest last."""
        final = self.place(ordinal, attempt, plan)
        folder = final.with_name(f"{attempt}.partial")
        (folder / "clips").mkdir(parents=True)
        (folder / "spectrum").mkdir()
        made = [clip.write(folder) for clip in clips]
        listed = {name: value for _, names in made for name, value in names.items()}
        about = {
            "version": "example-1",
            "plan": plan,
            "ordinal": ordinal,
            "attempt": str(attempt),
            "source": "/invented/one.iq",
            "source_start": START.isoformat(),
            "source_rate_hz": RATE,
            "source_centre_hz": CENTRE,
            "source_samples": LENGTH,
            **(info or {}),
        }
        with closing(sqlite3.connect(folder / "clips.db")) as db:
            db.executescript(INDEX)
            db.executemany(
                "insert into info values(?,?)", [(k, json.dumps(v)) for k, v in about.items()]
            )
            for clip, (row, _) in zip(clips, made, strict=True):
                db.execute(f"insert into clip values({','.join('?' * 15)})", row)
                item = (f"old key {clip.key}", clip.key, "message", clip.protocol, clip.centre)
                db.execute("insert into clip_item values(?,?,?,?,?,0,0,1)", item)
            db.executemany("insert into skipped values(?,?,?,?,?)", skipped)
            spoil(db)
            db.commit()
        self.spectrum(folder / "spectrum")
        for name in ("clips.db", "spectrum/tiles.bin", "spectrum/index.json"):
            listed[name] = hashlib.sha256((folder / name).read_bytes()).hexdigest()
        (folder / "manifest.json").write_text(json.dumps({"files": listed}))
        folder.rename(final)
        return final

    def spectrum(self, folder: Path) -> None:
        """Two levels: 512 columns of 187.5 Hz in rows of 0.25 s, then half of both."""
        tiles, levels, body = [], [], b""
        for level, (bins, rows, planes) in enumerate(
            ((512, 240, ["mean"]), (256, 120, ["mean", "peak"]))
        ):
            levels.append(
                {
                    "bins": bins,
                    "rows": rows,
                    "bin_hz": RATE / bins,
                    "row_seconds": 0.25 * 2**level,
                    "planes": planes,
                }
            )
            for plane in planes:
                for column in range(bins // 256):
                    tile = zlib.compress(bytes(n % 251 for n in range(rows * 256)))
                    tiles.append(
                        [level, plane, 0, column, len(body), len(tile), rows, *self.beside]
                    )
                    body += tile
        (folder / "tiles.bin").write_bytes(body)
        index = {
            "version": 1,
            "tile": 256,
            "db_low": -150.0,
            "db_step": 0.5,
            "levels": levels,
            "tiles": tiles,
            "rate_hz": RATE,
            "centre_hz": CENTRE,
            "start": START.isoformat(),
            "samples": LENGTH,
            "source": "/invented/one.iq",
            "gaps": [],
            **({} if self.digests is None else {"tile_digests": self.digests}),
        }
        (folder / "index.json").write_text(json.dumps(index))

    def load(
        self,
        *rows: tuple,
        ordinal: int = 1,
        plan: str = PLAN,
        version: str = "1",
        alone: bool = False,
    ) -> None:
        """Load a recording as a harvest does, or alone as "listen sync" does.

        A row is a name, kind, type, Hz, second and extras.
        """
        path = self.world.folder / f"{plan[:4]}-{ordinal}-{version}.db"
        found = []
        for name, kind, mode, hz, second, *more in rows:
            row = {"mode": mode, "frequency_hz": hz, "sample_offset": round(second * RATE)}
            row |= {"utc": (START + timedelta(seconds=second)).isoformat(), **(more or [{}])[0]}
            if kind == "messages":
                decoded = {"text": name} | row.get("decoded", {})
                row |= {"passed": True, "check": "example", "decoded": decoded}
            found.append((kind, row))
        source = {"path": f"/invented/{ordinal}.iq", "uid": digest(f"recording {ordinal}")}
        source = {**source, "start": START.isoformat(), "seconds": 60, "hz": CENTRE, "fs": RATE}
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, found, source)
        owner = digest(f"recording:{plan}:{ordinal}")
        sealed = digest(f"{plan}{ordinal}{version}")
        if alone:
            listen_search.sync(self.world.pg, path)
        else:
            listen_search.sync(self.world.pg, path, owner=owner, part="events", digest=sealed)
        self.keys = dict(
            self.world.pg.execute(
                """SELECT concat(e.freq_hz,' ',round(e.sample_start/r.rate)),e.event_key
                FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE r.uid=%s""",
                (self.recording(ordinal),),
            ).fetchall()
        )

    @staticmethod
    def recording(ordinal: int = 1) -> UUID:
        return UUID(hex=digest(f"recording {ordinal}")[:32])

    def read(self) -> bool:
        return on(self.world, lambda db: media.catch_up(db, self.root))

    def look(self) -> None:
        """Let a day pass, and compare the files again."""
        self.world.pg.execute("UPDATE viewer_derived.clip_set SET looked=looked-interval '2 days'")
        assert self.read()

    def ask(self, work: Callable) -> Any:
        async def go(db: Database) -> Any:
            async with db.read() as conn:
                return await work(conn)

        return on(self.world, go)

    def item(self, hz: int, second: int) -> catalogue.Found:
        key = self.keys[f"{hz} {second}"]
        return self.ask(lambda conn: catalogue._item(conn, key, ""))[2]

    def states(self) -> dict[str, int]:
        """How many clips have each state, as the lookup gives it."""
        rows = self.world.pg.execute(
            """SELECT CASE s.state WHEN 'available' THEN c.state ELSE s.state END,count(*)
            FROM viewer_derived.clip c JOIN viewer_derived.clip_set s ON s.id=c.set_id GROUP BY 1"""
        )
        return dict(rows.fetchall())

    def health(self) -> dict[str, Any]:
        return self.world.browser().get("/api/v1/health").json()["clips"]

    def rows(self) -> dict[str, list]:
        """Every row with the transaction that wrote it."""
        tables = ("clip_set", "clip", "clip_skip", "spectrum", "original_removed")
        return {
            table: self.world.pg.execute(
                f"SELECT xmin::text,ctid::text,t::text FROM viewer_derived.{table} t ORDER BY 3"
            ).fetchall()
            for table in tables
        }


@pytest.fixture
def shelf(world: World) -> Shelf:
    root = world.folder / "sets"
    root.mkdir()
    (root / "claims").mkdir()  # a folder of its maker, which is no plan
    with world.config.open("a") as config:
        config.write("[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n")
    world.settings = resolve(load_config(world.config).viewer, world.folder)
    return Shelf(world, root)


def message(second: float, hz: int = CENTRE, name: str = "hello", **more: Any) -> tuple:
    return (name, "messages", "example", hz, second, {"seconds": 1, **more})


def test_the_worker_reads_a_set_and_says_what_a_clip_holds(shelf: Shelf, request) -> None:
    shelf.load(message(20))
    clip = Made(19.5, 3.0)
    folder = shelf.write([clip])
    request.getfixturevalue("running")
    soon(lambda: shelf.health()["clips"] == 1, 30)
    [found] = shelf.item(CENTRE, 20).clips
    body = (folder / "clips" / f"{clip.key}.sigmf-data.zst").read_bytes()
    assert (found.first, found.samples, found.rate_hz, found.stored) == (
        round(19.5 * RATE),
        3 * RATE,
        16_000,
        48_000,
    )
    assert (found.centre_hz, found.width_hz, found.scale) == (CENTRE, 12_000, 900)
    assert (found.sha256, found.bytes) == (hashlib.sha256(body).hexdigest(), len(body))
    assert (found.start, found.state, found.whole) == (
        START + timedelta(seconds=19.5),
        "available",
        True,
    )
    assert shelf.root.joinpath(*found.folder) == folder / "clips"
    [recording] = shelf.world.pg.execute("SELECT recording FROM viewer_derived.clip_set").fetchall()
    assert recording == (shelf.recording(),)


def test_a_half_written_set_is_ignored(shelf: Shelf) -> None:
    shelf.load(message(20))
    whole = shelf.write([Made(19, 3)])
    sealed = whole / "manifest.json"
    for unfinished in (whole.with_name("1.partial"), whole.with_name("1.tmp"), whole):
        if unfinished != whole:
            shutil.copytree(whole, unfinished)
    text = sealed.read_bytes()
    sealed.unlink()
    assert shelf.read()
    assert not shelf.rows()["clip_set"]
    assert shelf.item(CENTRE, 20).why == ["waiting"]
    sealed.write_bytes(text)
    assert shelf.read()
    assert len(shelf.item(CENTRE, 20).clips) == 1


def test_a_link_outlives_the_key(shelf: Shelf) -> None:
    shelf.load(message(20), message(40))
    first, other = Made(19, 3), Made(39, 3)
    shelf.write([first, other, Made(19, 3, centre=CENTRE + 25_000)])
    assert shelf.read()
    old = shelf.keys[f"{CENTRE} 20"]
    assert [clip.key for clip in shelf.item(CENTRE, 20).clips] == [first.key]
    shelf.load(message(20.01), message(40), version="2")  # a better decoder puts it a little later
    new = shelf.keys[f"{CENTRE} 20"]
    assert new != old
    assert [clip.key for clip in shelf.item(CENTRE, 20).clips] == [first.key]
    assert [clip.key for clip in shelf.item(CENTRE, 40).clips] == [other.key]
    with pytest.raises(Problem, match="not in the search copy"):
        shelf.ask(lambda conn: catalogue._item(conn, old, ""))


def test_the_clip_with_all_of_an_item_comes_first(shelf: Shelf) -> None:
    shelf.load(message(20, duration_s=4.0), message(50))
    part, whole = Made(18, 3), Made(19, 6, width=15_000.0)
    shelf.write([part, whole, Made(10, 10), Made(24, 3)])  # the last two only touch it
    assert shelf.read()
    [(seconds,)] = shelf.world.pg.execute(
        "SELECT seconds FROM radio.event WHERE sample_start=%s", (20 * RATE,)
    )
    assert seconds == 4
    assert [(clip.key, clip.whole) for clip in shelf.item(CENTRE, 20).clips] == [
        (whole.key, True),
        (part.key, False),
    ]
    assert shelf.item(CENTRE, 50).why == ["other"]


def test_why_there_is_no_clip(shelf: Shelf) -> None:
    unknown = {"duration_s": 0.5, "snr_db": 25.0}
    shelf.load(
        message(20, BUSY),
        ("faint", "observations", "unknown", FAINT, 20, unknown),
        ("out", "observations", "unknown", WIDE, 20, unknown),
        (
            "secret",
            "calls",
            "dmr",
            SECRET,
            20,
            {"seconds": 5, "encrypted": "yes", "status": "encrypted"},
        ),
        ("clear", "calls", "dmr", SECRET, 40, {"seconds": 5, "status": "ok"}),
        message(20, CENTRE + 200),
    )
    shelf.write(
        [
            Made(
                10, 25, centre=SECRET, width=60_000.0, rate=80_000
            ),  # wide enough for four of them
            Made(39, 7, centre=SECRET),
        ],
        skipped=(
            ("message", "example", BUSY, "busy channel: outside the kept sample", 7),
            ("observation", "unknown", FAINT, "under 9 dB over noise", 3),
            ("observation", "unknown", WIDE, "digital TV band: spectrum only", 1),
            ("call", "dmr", SECRET, "encrypted", 1),
        ),
    )
    assert shelf.read()
    assert shelf.item(BUSY, 20).why == ["sampled"]
    assert shelf.item(FAINT, 20).why == ["too_weak"]
    # A wide clip of something else covers these two, and that must not give them away.
    assert shelf.item(SECRET, 20) == catalogue.Found(why=["encrypted"])
    assert shelf.item(WIDE, 20) == catalogue.Found(why=["excluded"])
    # A clear call on the frequency of an encrypted one has its clip.
    assert len(shelf.item(SECRET, 40).clips) == 1

    stretch = lambda hz, second: shelf.ask(
        lambda conn: catalogue.at(conn, shelf.recording(), hz, second * RATE, RATE)
    )
    assert stretch(SECRET, 21) == catalogue.Found(why=["encrypted"])
    assert stretch(SECRET, 30) == catalogue.Found(why=["encrypted"])  # its clip holds the call
    assert len(stretch(SECRET, 40).clips) == 1
    assert stretch(FAINT, 1).why == ["too_weak"]

    shelf.load(message(5), ordinal=2)
    assert shelf.read()
    assert shelf.item(CENTRE, 5).why == ["waiting"]
    (shelf.root / "removed.json").write_text(json.dumps({PLAN: [2]}))
    assert shelf.read()
    assert shelf.item(CENTRE, 5).why == ["original_removed"]
    for other in ({"version": 1, "removed": []}, {"removed": [{"plan": PLAN}]}, [PLAN], 5):
        (shelf.root / "removed.json").write_text(json.dumps(other))
        assert shelf.read()
        assert shelf.item(CENTRE, 5).why == ["original_removed"]
    (shelf.root / "removed.json").unlink()
    assert shelf.read()
    assert shelf.item(CENTRE, 5).why == ["original_removed"]
    assert set(catalogue.WHY) >= {
        "encrypted",
        "excluded",
        "too_weak",
        "sampled",
        "waiting",
        "original_removed",
    }


@pytest.mark.parametrize(
    ("detail", "code"),
    [
        ("inside an encrypted call", "encrypted"),
        ("carrier of a TETRA network that encrypts its traffic", "encrypted"),
        ("TETRA slot in use for traffic, or not placed", "encrypted"),
        ("format not wanted: dab", "excluded"),
        ("broadcast FM band", "excluded"),
        ("VDL2 channels", "excluded"),
        ("Mode S and ADS-B", "excluded"),
        ("under 6 dB over noise", "too_weak"),
        ("outside the recording", "other"),
        ("the same call was also read as encrypted", "encrypted"),
        ("a reason of next year", "other"),
    ],
)
def test_reasons_in_the_format(detail: str, code: str) -> None:
    assert catalogue.meaning(detail)[0] == code
    assert catalogue.meaning(detail, "a code of next year")[0] == code


@pytest.mark.parametrize(
    ("short", "code", "always"),
    [
        *((short, "encrypted", False) for short in ("encrypted", "encrypted-twin")),
        *((short, "encrypted", False) for short in ("encrypted-time", "tetra-slot")),
        ("tetra-carrier", "encrypted", True),
        ("format", "excluded", True),
        ("band", "excluded", True),
        ("weak", "too_weak", False),
        ("busy", "sampled", False),
        ("outside", "other", False),
    ],
)
def test_a_known_code_counts_more_than_the_text(short: str, code: str, always: bool) -> None:
    assert catalogue.meaning("a text of next year", short) == (code, always)


def newer(silent: dict[str, int] | None = None, codes: dict[str, str] | None = None) -> Callable:
    """Add the columns that newer sets have."""

    def change(db: sqlite3.Connection) -> None:
        db.execute("alter table clip add column partly_silent integer")
        db.execute("alter table skipped add column code text")
        db.execute("update clip set partly_silent=0")
        for key, mark in (silent or {}).items():
            db.execute("update clip set partly_silent=? where key=?", (mark, key))
        for reason, code in (codes or {}).items():
            db.execute("update skipped set code=? where reason=?", (code, reason))

    return change


def test_a_set_names_its_recording(shelf: Shelf) -> None:
    # The results are loaded under another plan, so the plan and number do not lead there.
    shelf.load(message(20), plan=NEXT_PLAN)
    shelf.write([Made(19, 3)])
    assert shelf.read()
    assert shelf.item(CENTRE, 20).why == ["waiting"]
    shelf.write([Made(19, 3)], attempt=2, info={"recording_uid": digest("recording 1")})
    assert shelf.read()
    assert len(shelf.item(CENTRE, 20).clips) == 1
    # A name that is not in the search copy leaves the plan and number to decide.
    shelf.load(message(20), ordinal=2)
    shelf.write([Made(19, 3)], ordinal=2, info={"recording_uid": digest("recording 9")})
    assert shelf.read()
    assert len(shelf.item(CENTRE, 20).clips) == 1
    shelf.write([], ordinal=3, info={"recording_uid": 5})
    assert shelf.read()
    assert shelf.health()["sets_refused"] == 1


def test_a_search_copy_without_harvest_tables(shelf: Shelf) -> None:
    shelf.world.pg.execute("DROP TABLE radio.harvest_source CASCADE")
    shelf.load(message(20), alone=True)
    shelf.write([Made(19, 3)])
    assert shelf.read()
    assert shelf.item(CENTRE, 20).why == ["waiting"]  # nothing says which recording it is
    shelf.write([Made(19, 3)], attempt=2, info={"recording_uid": digest("recording 1")})
    assert shelf.read()
    assert [clip.whole for clip in shelf.item(CENTRE, 20).clips] == [True]


def test_the_mark_says_which_clips_are_partly_silent(shelf: Shelf) -> None:
    shelf.load(message(20), message(23), message(20, BUSY))
    masked = Made(
        19, 10, kept=[[16_000, 24_000]]
    )  # not of the type that is looked at without a mark
    full = Made(19, 10, centre=BUSY, protocol="tetra", kept=[[0, 1]])  # must not be looked at
    key = lambda clip: digest(f"{19 * RATE} {clip.centre} {clip.width} {clip.seconds}")
    shelf.write([masked, full], spoil=newer({key(masked): 1}))
    assert shelf.read()
    assert [clip.key for clip in shelf.item(CENTRE, 20).clips] == [masked.key]
    assert shelf.item(CENTRE, 23).why == ["other"]
    assert len(shelf.item(BUSY, 20).clips) == 1
    shelf.write([Made(19, 10)], attempt=2, spoil=newer({key(masked): 1}))  # its sidecar disagrees
    assert shelf.read()
    assert shelf.health()["sets_refused"] == 1


def test_a_call_that_was_also_read_as_encrypted(shelf: Shelf) -> None:
    clear = {"seconds": 5, "status": "ok"}
    calls = (("a", "calls", "dmr", SECRET, second, clear) for second in (10, 30))
    shelf.load(*calls)
    text = "a text of next year"
    shelf.write(
        [Made(9, 7, centre=SECRET), Made(33, 6, centre=SECRET)],  # the second holds only an end
        skipped=(("call", "dmr", SECRET, text, 1),),
        spoil=newer(codes={text: "encrypted-twin"}),
    )
    assert shelf.read()
    assert [clip.whole for clip in shelf.item(SECRET, 10).clips] == [True]
    assert shelf.item(SECRET, 30) == catalogue.Found(why=["encrypted"])


def stretch(shelf: Shelf, second: float, seconds: float = 1) -> catalogue.Found:
    first, samples = round(second * RATE), round(seconds * RATE)
    return shelf.ask(lambda conn: catalogue.at(conn, shelf.recording(), SECRET, first, samples))


@pytest.mark.parametrize("short", ["encrypted-twin", "encrypted-time"])
def test_a_partly_silent_clip_does_not_show_a_hidden_call(shelf: Shelf, short: str) -> None:
    """The second clip runs past both ends of its call, but it is silent in a part of it."""
    more = {"seconds": 4, "status": "ok"}
    shelf.load(*(("a", "calls", "dmr", SECRET, second, more) for second in (10, 20)))
    clip = Made(19, 7, centre=SECRET, kept=[[0, 32_000], [3 * 16_000, 4 * 16_000]])
    key = digest(f"{19 * RATE} {SECRET} {clip.width} {clip.seconds}")
    shelf.write(
        [Made(9, 6, centre=SECRET), clip],
        skipped=(("call", "dmr", SECRET, "a text of next year", 1),),
        spoil=newer({key: 1}, {"a text of next year": short}),
    )
    assert shelf.read()
    assert [found.whole for found in shelf.item(SECRET, 10).clips] == [True]
    assert shelf.item(SECRET, 20) == catalogue.Found(why=["encrypted"])


def test_a_stretch_in_a_call_that_was_read_both_ways(shelf: Shelf) -> None:
    clear = {"seconds": 5, "status": "ok"}
    hidden = {"seconds": 5, "encrypted": "yes", "status": "encrypted"}
    shelf.load(
        ("a", "calls", "dmr", SECRET, 10, clear),
        ("b", "calls", "dmr", SECRET, 30, clear),
        ("c", "calls", "dmr", SECRET, 45, clear),
        ("d", "calls", "dmr", SECRET, 45, hidden),
    )
    text = "the same call was also read as encrypted"
    clips = [Made(start, seconds, centre=SECRET) for start, seconds in ((9, 7), (33, 6), (44, 7))]
    shelf.write(clips, skipped=(("call", "dmr", SECRET, text, 2),))
    assert shelf.read()
    assert [clip.whole for clip in stretch(shelf, 11).clips] == [True]
    assert stretch(shelf, 33.5) == catalogue.Found(why=["encrypted"])  # its call began before it
    assert stretch(shelf, 46) == catalogue.Found(why=["encrypted"])  # the clear one is no excuse
    # No call is there, but the clip that holds it has the end of one.
    assert stretch(shelf, 37) == catalogue.Found(why=["encrypted"])


def test_a_stretch_in_a_hidden_item_without_a_sample_or_in_a_message(shelf: Shelf) -> None:
    hidden = {"seconds": 5, "encrypted": "yes", "status": "encrypted"}
    shelf.load(
        ("a", "calls", "dmr", SECRET, 10, hidden),
        ("b", "messages", "dmr", SECRET, 30, {"seconds": 2, "protected": True}),
    )
    shelf.world.pg.execute("UPDATE radio.event SET sample_start=NULL WHERE kind='call'")
    shelf.write([Made(start, 4, centre=SECRET) for start in (11, 16, 30, 33, 39)])
    assert shelf.read()
    assert stretch(shelf, 11) == catalogue.Found(why=["encrypted"])
    # A message has no length in the search copy, so it may be as long as a packet can be.
    assert stretch(shelf, 30) == catalogue.Found(why=["encrypted"])
    assert stretch(shelf, 36) == catalogue.Found(why=["encrypted"])
    for second in (17, 40):
        assert len(stretch(shelf, second).clips) == 1


def test_a_clear_call_does_not_excuse_an_encrypted_one_beside_it(shelf: Shelf) -> None:
    """A wide clip holds both. The stretch, and the clear call, are refused with it."""
    shelf.load(
        (
            "a",
            "calls",
            "dmr",
            SECRET,
            10,
            {"seconds": 5, "encrypted": "yes", "status": "encrypted"},
        ),
        ("b", "calls", "dmr", SECRET, 20, {"seconds": 5, "status": "ok"}),
    )
    shelf.write([Made(8, 20, centre=SECRET)])
    assert shelf.read()
    for first, seconds in ((8, 20), (10, 1), (21, 2), (26, 1)):
        assert stretch(shelf, first, seconds) == catalogue.Found(why=["encrypted"])
    assert shelf.item(SECRET, 20) == catalogue.Found(why=["encrypted"])
    clean = Made(19, 7, centre=SECRET)
    shelf.write([Made(8, 20, centre=SECRET), clean], attempt=2)
    assert shelf.read()
    assert [clip.key for clip in shelf.item(SECRET, 20).clips] == [clean.key]
    assert [clip.key for clip in stretch(shelf, 8, 20).clips] == [clean.key]


def test_a_call_that_was_cut_beside_an_encrypted_one(shelf: Shelf) -> None:
    """The set left out a call here, and no clip holds all of either clear one."""
    clear = {"seconds": 6, "status": "ok"}
    shelf.load(
        (
            "a",
            "calls",
            "dmr",
            SECRET,
            10,
            {"seconds": 5, "encrypted": "yes", "status": "encrypted"},
        ),
        ("b", "calls", "dmr", SECRET, 17, clear),
        ("c", "calls", "dmr", SECRET, 40, clear),
    )
    near, far = Made(18, 6, centre=SECRET), Made(41, 6, centre=SECRET)
    shelf.write([near, far], skipped=(("call", "dmr", SECRET, "inside an encrypted call", 1),))
    assert shelf.read()
    # The encrypted call says why the first was cut. Nothing says it for the other.
    assert [(clip.key, clip.whole) for clip in shelf.item(SECRET, 17).clips] == [(near.key, False)]
    assert shelf.item(SECRET, 40) == catalogue.Found(why=["encrypted"])


EXCLUDED = [
    ("call", "dmr", "digital TV band: spectrum only"),
    ("message", "example", "format not wanted: example"),
    ("observation", "unknown", "an invented band"),
    ("observation", "example", "format not wanted: example"),
]


@pytest.mark.parametrize("aside", [0, 6_250, -6_250])
@pytest.mark.parametrize("skip", EXCLUDED)
def test_an_exclusion_holds_for_all_that_is_on_the_frequency(
    shelf: Shelf, skip: tuple, aside: int
) -> None:
    """Whatever the set said it of, an item and a stretch get the same answer."""
    kind, protocol, text = skip
    shelf.load(("a", "calls", "dmr", SECRET, 20, {"seconds": 2, "status": "ok"}))
    wide = Made(18, 6, centre=SECRET + 20_000, width=60_000.0, rate=80_000)
    shelf.write([wide], skipped=((kind, protocol, SECRET + aside, text, 1),))
    assert shelf.read()
    assert stretch(shelf, 20, 2) == catalogue.Found(why=["excluded"])
    assert stretch(shelf, 50) == catalogue.Found(why=["excluded"])
    assert shelf.item(SECRET, 20) == catalogue.Found(why=["excluded"])


@pytest.mark.parametrize("protocol", ["unknown", "tetra"])
def test_a_carrier_that_encrypts_rules_out_what_is_not_decoded(shelf: Shelf, protocol: str) -> None:
    shelf.load(
        ("a", "messages", "tetra", SECRET, 20, {}),
        ("b", "observations", "unknown", SECRET, 22, {"duration_s": 0.5, "snr_db": 25.0}),
    )
    text = "carrier of a TETRA network that encrypts its traffic"
    clip = Made(18, 6, centre=SECRET)
    shelf.write([clip], skipped=(("observation", protocol, SECRET, text, 1),))
    assert shelf.read()
    assert stretch(shelf, 20) == catalogue.Found(why=["encrypted"])
    assert shelf.item(SECRET, 22) == catalogue.Found(why=["encrypted"])
    # Its open control messages have clips.
    assert [found.key for found in shelf.item(SECRET, 20).clips] == [clip.key]


def test_a_stretch_with_an_item_that_was_left_out(shelf: Shelf) -> None:
    """The set left out one of the signals as encrypted. Nothing else says why."""
    signal = {"duration_s": 6, "snr_db": 25.0}
    shelf.load(
        ("a", "observations", "example", SECRET, 10, signal),
        ("b", "observations", "example", SECRET, 30, signal),
        message(50, SECRET),
    )
    clips = [Made(9, 8, centre=SECRET), Made(33, 9, centre=SECRET), Made(49, 3, centre=SECRET)]
    skip = ("observation", "example", SECRET, "inside an encrypted call", 1)
    shelf.write(clips, skipped=(skip,))
    assert shelf.read()
    first, _, last = (clip.key for clip in clips)
    assert [clip.key for clip in shelf.item(SECRET, 10).clips] == [first]
    assert [clip.key for clip in stretch(shelf, 10, 6).clips] == [first]
    assert shelf.item(SECRET, 30) == catalogue.Found(why=["encrypted"])
    assert stretch(shelf, 30, 6) == catalogue.Found(why=["encrypted"])
    assert stretch(shelf, 34) == catalogue.Found(why=["encrypted"])  # its clip holds the stretch
    assert stretch(shelf, 41, 3) == catalogue.Found(why=["encrypted"])  # it may be one itself
    assert [clip.key for clip in stretch(shelf, 50).clips] == [last]


def test_a_stretch_has_the_reason_of_any_item_there(shelf: Shelf) -> None:
    busy = ("message", "example", SECRET, "busy channel: outside the kept sample", 7)
    weak = ("observation", "unknown", SECRET, "under 9 dB over noise", 3)
    shelf.write([], skipped=(weak, busy))
    shelf.load(message(20, SECRET))
    assert shelf.read()
    assert stretch(shelf, 20).why == ["sampled", "too_weak"]
    assert shelf.item(SECRET, 20).why == ["sampled"]


def test_no_clip_with_an_encrypted_sample_is_given_out(shelf: Shelf) -> None:
    """Random calls and clips on many channels, against a model that looks at each half second."""
    chance = random.Random(26)
    calls, clips = [], []
    channels = [SECRET + 100_000 * n for n in range(1, 31)]
    for hz in channels:
        for second in chance.sample(range(50), 5):
            about = {"seconds": chance.randint(1, 8), "status": "ok"}
            if chance.random() < 0.4:
                about |= {"encrypted": "yes", "status": "encrypted"}
            if chance.random() < 0.7:
                about["slot"] = chance.choice((1, 2))
            if chance.random() < 0.5:
                about |= {"source": f"invented {chance.randrange(3)}", "destination": "all"}
            calls.append(("a", "calls", "dmr", hz, second, about))
        for start in chance.sample(range(55), 6):
            seconds = chance.randint(1, min(12, 60 - start))
            silent = chance.randint(0, seconds - 1) if chance.random() < 0.4 else 0
            kept = [[silent * 16_000, (seconds - silent) * 16_000]] if silent else None
            clips.append(Made(start, seconds, centre=hz, protocol="tetra", kept=kept))
    skips, out = [], set()
    for hz in channels[::3]:  # said of any kind of item, on the frequency or beside it
        kind, protocol, text = chance.choice(EXCLUDED)
        aside = chance.choice((0, 2_500, -6_250, 6_250, 6_251, -6_251))
        skips.append((kind, protocol, hz + aside, text, 1))
        if abs(aside) <= 6_250:
            out.add(hz)
    assert 0 < len(out) < len(skips)
    shelf.load(*calls)
    shelf.write(clips, skipped=tuple(skips))
    assert shelf.read()
    heard = shelf.world.pg.execute(
        """SELECT freq_hz,sample_start/%s,seconds,encrypted,c.slot,fields->>'source',event_key
        FROM radio.event e JOIN radio.call c ON c.event_id=e.id""",
        (RATE,),
    ).fetchall()
    offered = refused = 0
    for hz in channels:
        here = [row[1:] for row in heard if row[0] == hz]
        bad = {row[-1] for row in here if row[2]}
        for _ in here:  # what was read both ways, in as many steps as there are calls
            for a, long, _, slot, who, key in here:
                for b, other, _, other_slot, name, twin in here:
                    if (
                        key in bad
                        and who
                        and who == name
                        and a < b + other
                        and b < a + long
                        and (slot is None or other_slot is None or slot == other_slot)
                    ):
                        bad.add(twin)
        halves = [half / 2 for half in range(120)]
        dark = set()
        for at in halves:
            now = [row for row in here if row[0] <= at < row[0] + row[1]]
            clear = {row[3] for row in now if row[-1] not in bad} - {None}
            if any(row[-1] in bad and not (row[3] and clear - {row[3]}) for row in now):
                dark.add(at)
        holds = {}
        for clip in (clip for clip in clips if clip.centre == hz):
            silent = clip.kept[0][0] / 16_000 if clip.kept else 0
            holds[clip.key] = {
                at for at in halves if clip.start + silent <= at < clip.start + clip.seconds
            }
        clean = {key for key, samples in holds.items() if not samples & dark}

        def check(
            found: catalogue.Found, wanted: set[float], holds=holds, clean=clean, hz=hz
        ) -> None:
            nonlocal offered, refused
            if hz in out:
                assert found == catalogue.Found(why=["excluded"])
                return
            touching = {key for key, samples in holds.items() if samples & wanted}
            assert {clip.key for clip in found.clips} == touching & clean
            assert all(clip.whole == (wanted <= holds[clip.key]) for clip in found.clips)
            if touching and not found.clips:
                assert found.why == ["encrypted"]
            offered += len(found.clips)
            refused += len(touching - clean)

        for start in range(0, 60, 4):
            first = lambda conn, start=start, hz=hz: catalogue.at(
                conn, shelf.recording(), hz, start * RATE, 4 * RATE
            )
            check(shelf.ask(first), {at for at in halves if start <= at < start + 4})
        for start, long, _, _, _, key in here:
            _, _, found = shelf.ask(lambda conn, key=key: catalogue._item(conn, key, ""))
            same = lambda conn, start=start, long=long, hz=hz: catalogue.at(
                conn, shelf.recording(), hz, start * RATE, round(long * RATE)
            )
            # An encrypted call has no clip, but in its time a clear one can have its own.
            check(shelf.ask(same), {at for at in halves if start <= at < start + long})
            assert key in bad or shelf.ask(same) == found
            if key in bad and hz in out:  # either is true
                assert found.why in (["encrypted"], ["excluded"])
                assert not found.clips
            elif key in bad:
                assert found == catalogue.Found(why=["encrypted"])
            else:
                check(found, {at for at in halves if start <= at < start + long})
    assert offered > 100
    assert refused > 100


def test_tile_digests(shelf: Shelf) -> None:
    index = lambda folder: json.loads((folder / "spectrum/index.json").read_text())
    folder = shelf.write([])
    count = len(index(folder)["tiles"])
    shelf.digests = [digest(str(n))[:32] for n in range(count)]
    shelf.write([], ordinal=2)
    shelf.digests = shelf.digests[1:]
    shelf.write([], ordinal=3)
    assert shelf.read()
    assert (shelf.health()["spectrums"], shelf.health()["sets_refused"]) == (2, 1)


def test_silence_is_not_a_signal(shelf: Shelf) -> None:
    shelf.load(*(message(second) for second in (20, 23, 26)))
    # Seconds 19 to 29, of which only 20.0 to 21.5 and the second half of 26 are not silence.
    clip = Made(19, 10, protocol="tetra", kept=[[16_000, 24_000], [7 * 16_000 + 8_000, 8_000]])
    folder = shelf.write([clip])
    assert shelf.read()
    assert [found.whole for found in shelf.item(CENTRE, 20).clips] == [True]
    assert shelf.item(CENTRE, 23).why == ["other"]
    side = folder / "clips" / f"{clip.key}.sigmf-meta"
    text = side.read_bytes()
    side.write_bytes(text.replace(b"kept_samples", b"kept_sampler"))
    shelf.world.pg.execute("DELETE FROM viewer_derived.clip_set")
    assert shelf.read()
    assert not shelf.item(CENTRE, 20).clips  # the places without silence are not known
    assert shelf.states() == {"changed": 1}
    side.write_bytes(text)
    shelf.look()
    assert shelf.read()
    assert [found.whole for found in shelf.item(CENTRE, 20).clips] == [True]
    assert shelf.item(CENTRE, 23).why == ["other"]


def test_a_set_may_say_more_than_the_format_names(shelf: Shelf) -> None:
    shelf.load(message(20), message(20, BUSY))
    shelf.beside = (digest("a tile"),)

    def more(db: sqlite3.Connection) -> None:
        for table in ("clip", "clip_item", "skipped"):
            db.execute(f"alter table {table} add column later text default 'new'")
        db.execute("create table later(one text)")

    skipped = (("message", "example", BUSY, "busy channel: outside the kept sample", 1),)
    shelf.write([Made(19, 3)], skipped=skipped, info={"later": "new"}, spoil=more)
    assert shelf.read()
    assert [clip.whole for clip in shelf.item(CENTRE, 20).clips] == [True]
    assert shelf.item(CENTRE, 20).clips[0].state == "available"
    assert shelf.item(BUSY, 20).why == ["sampled"]
    assert shelf.health()["sets_refused"] == 0


def test_a_spectrum_without_clips(shelf: Shelf) -> None:
    shelf.load(message(20))
    folder = shelf.write([])
    assert shelf.read()
    find = lambda: shelf.ask(lambda conn: catalogue.spectrum(conn, shelf.recording()))
    found = find()
    assert (found.low_hz, found.high_hz) == (CENTRE - RATE // 2, CENTRE + RATE // 2)
    assert (found.start, found.seconds) == (START, 60)
    assert (found.finest_hz, found.finest_seconds) == (187.5, 0.25)
    assert [(level["bins"], level["rows"], level["planes"]) for level in found.levels] == [
        (512, 240, ["mean"]),
        (256, 120, ["mean", "peak"]),
    ]
    assert found.sha256 == hashlib.sha256((folder / "spectrum/tiles.bin").read_bytes()).hexdigest()
    assert shelf.item(CENTRE, 20).why == ["other"]
    assert (shelf.health()["spectrums"], shelf.health()["clips"]) == (1, 0)
    assert shelf.ask(lambda conn: catalogue.spectrum(conn, shelf.recording(9))) is None
    (folder / "spectrum/tiles.bin").write_bytes(b"other")
    shelf.look()
    assert find().state == "changed"
    assert shelf.health()["spectrums_damaged"] == 1


def test_files_that_go_change_and_come_back(shelf: Shelf) -> None:
    shelf.load(message(20), message(30), message(40))
    clips = [Made(second, 3) for second in (19, 29, 39)]
    folder = shelf.write(clips)
    assert shelf.read()
    first, second = (folder / "clips" / f"{clip.key}.sigmf-data.zst" for clip in clips[:2])
    side = folder / "clips" / f"{clips[2].key}.sigmf-meta"
    kept = {path: path.read_bytes() for path in (first, second, side)}
    first.unlink()
    second.write_bytes(bytes(len(kept[second])))  # the same size, so only its bytes can tell
    side.write_bytes(b"{}")
    shelf.look()
    assert shelf.states() == {"missing": 1, "changed": 2}
    assert [clip.state for clip in shelf.item(CENTRE, 20).clips] == ["missing"]
    assert [clip.state for clip in shelf.item(CENTRE, 30).clips] == ["changed"]
    assert {k: v for k, v in shelf.health().items() if v} == {
        "state": "available",
        "spectrums": 1,
        "clips": 3,
        "clips_missing": 1,
        "clips_changed": 2,
    }
    for path, content in kept.items():
        path.write_bytes(content)
    shelf.look()
    assert shelf.states() == {"available": 3}

    away = folder.with_name("away")
    folder.rename(away)
    assert shelf.read()
    assert shelf.states() == {"missing": 3}
    assert shelf.health()["sets_missing"] == 1
    assert [clip.state for clip in shelf.item(CENTRE, 20).clips] == ["missing"]
    away.rename(folder)
    assert shelf.read()
    assert shelf.states() == {"available": 3}


def test_storage_that_is_away_changes_nothing(shelf: Shelf) -> None:
    shelf.load(message(20))
    shelf.write([Made(19, 3)])
    assert shelf.read()
    before = shelf.rows()
    away = shelf.root.with_name("away")
    shelf.root.rename(away)
    assert not shelf.read()
    shelf.root.mkdir()  # an empty mount point
    assert not shelf.read()
    assert shelf.rows() == before
    shelf.root.rmdir()
    away.rename(shelf.root)
    assert shelf.read()
    assert shelf.rows() == before


def test_reading_twice_changes_nothing(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    shelf.load(message(20))
    skipped = (("message", "example", BUSY, "busy channel: outside the kept sample", 7),)
    shelf.write([Made(19, 3), Made(30, 2)], skipped=skipped)
    shelf.write([], ordinal=2)
    (shelf.root / "removed.json").write_text(json.dumps({PLAN: [3]}))
    assert shelf.read()
    before = shelf.rows()
    assert all(before.values())
    opened = []
    inner = media._bytes
    monkeypatch.setattr(media, "_bytes", lambda *all: opened.append(all) or inner(*all))
    assert shelf.read()
    assert shelf.rows() == before
    assert not opened  # and no manifest is read again


def test_a_run_that_is_cut_short_goes_on(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    for ordinal in range(1, 6):
        shelf.write([Made(ordinal, 1)], ordinal=ordinal)
    inner, done = media._write, []

    async def dies(db: Database, seal: Any, contents: Any) -> None:
        if len(done) == 2:
            raise asyncio.CancelledError
        await inner(db, seal, contents)
        done.append(seal.ordinal)

    monkeypatch.setattr(media, "_write", dies)
    with pytest.raises(asyncio.CancelledError):
        shelf.read()
    assert len(shelf.rows()["clip"]) == 2
    monkeypatch.setattr(media, "_write", inner)
    reading, read = media._read, []
    monkeypatch.setattr(media, "_read", lambda *all: read.append(all[1].ordinal) or reading(*all))
    assert shelf.read()
    assert sorted(read) == sorted({1, 2, 3, 4, 5} - set(done))
    assert len(shelf.rows()["clip"]) == 5


def test_a_newer_attempt_takes_over(shelf: Shelf) -> None:
    shelf.load(message(20))
    old, new = Made(19, 3), Made(18, 5)
    shelf.write([old, Made(40, 1)], attempt=9)
    assert shelf.read()
    folder = shelf.write([new], attempt=10)
    good = (folder / "clips.db").read_bytes()
    (folder / "clips.db").write_bytes(good[:-1] + b"?")
    assert shelf.read()
    assert [clip.key for clip in shelf.item(CENTRE, 20).clips] == [old.key]
    assert shelf.states() == {"available": 2}
    assert shelf.health()["sets_refused"] == 1
    (folder / "clips.db").write_bytes(good)
    shelf.world.pg.execute("UPDATE viewer_derived.clip_set SET retry=now()")
    assert shelf.read()
    [clip] = shelf.item(CENTRE, 20).clips
    assert (clip.key, clip.attempt) == (new.key, 10)
    assert len(shelf.rows()["clip"]) == 1  # those of the older attempt have been replaced
    assert shelf.health()["sets_refused"] == 0
    shutil.rmtree(folder)
    assert shelf.read()  # the older one is still there, but it is not what was catalogued
    assert shelf.states() == {"missing": 1}


def test_a_set_that_is_written_again_in_place(shelf: Shelf) -> None:
    shelf.load(message(20))
    folder = shelf.write([Made(19, 3)])
    assert shelf.read()
    shutil.rmtree(folder)
    new = Made(18, 5)
    shelf.write([new])
    assert shelf.read()
    assert [clip.key for clip in shelf.item(CENTRE, 20).clips] == [new.key]
    (folder / "manifest.json").write_text("{}")
    assert shelf.read()
    assert shelf.states() == {"changed": 1}
    assert [clip.state for clip in shelf.item(CENTRE, 20).clips] == ["changed"]


def outside(db: sqlite3.Connection) -> None:
    db.execute("update clip set key='../../../../private'")


def test_a_bad_set_is_refused_and_does_not_stop_the_others(
    shelf: Shelf, capfd: pytest.CaptureFixture[str]
) -> None:
    bad: dict[str, dict[str, Any]] = {
        "a name that leads out": {"spoil": outside},
        "another recording": {"info": {"ordinal": 77}},
        "no number": {"spoil": lambda db: db.execute("update clip set scale='EX-secret'")},
        "infinite": {"spoil": lambda db: db.execute("update clip set scale=9e999")},
        "before the start": {"spoil": lambda db: db.execute("update clip set source_first=-1")},
        "too large": {"spoil": lambda db: db.execute("update clip set rate_hz=1<<40")},
        "no text": {"skipped": (("call", "a\0b", 1, "encrypted", 1),)},
        "no table": {"spoil": lambda db: db.execute("drop table skipped")},
    }
    for ordinal, more in enumerate(bad.values(), 2):
        shelf.write([Made(1, 1)], ordinal=ordinal, **more)
    # The manifest lists the bad name too, so only the rule for names can refuse it.
    sealed = shelf.place(2) / "manifest.json"
    listed = json.loads(sealed.read_text())["files"]
    for name in list(listed):
        listed[f"clips/../../../../private.{name.partition('.')[2]}"] = listed[name]
    sealed.write_text(json.dumps({"files": listed}))
    last = len(bad) + 2
    linked = shelf.write([Made(1, 1)], ordinal=last)
    shutil.move(linked, shelf.root / "elsewhere")
    os.symlink(shelf.root / "elsewhere", linked)
    deep = shelf.write([Made(1, 1)], ordinal=last + 1) / "manifest.json"
    deep.write_text('{"files":' + "[" * 100_000)
    good = shelf.write([Made(1, 1)], ordinal=1)
    os.utime(good / "manifest.json", (1, 1))  # so that it is read last
    assert shelf.read()
    rows = shelf.world.pg.execute(
        "SELECT ordinal,attempt,refused FROM viewer_derived.clip_set ORDER BY 1"
    ).fetchall()
    assert rows[0] == (1, 1, None)
    assert rows[1:] == [
        *((ordinal, None, "bad_format") for ordinal in range(2, last)),
        (last + 1, None, "bad_format"),
    ]
    said = capfd.readouterr().err
    assert "bad_format" in said and "EX-secret" not in said and str(shelf.root) not in said
    shelf.load(message(5), ordinal=2)
    assert shelf.read()
    assert shelf.item(CENTRE, 5).why == ["unreadable"]
    shutil.rmtree(shelf.root / PLAN / "2")
    assert shelf.read()
    assert shelf.item(CENTRE, 5).why == ["waiting"]


def test_a_set_that_comes_before_its_recording(shelf: Shelf) -> None:
    clip = Made(19, 3)
    shelf.write([clip])
    assert shelf.read()
    shelf.load(message(20))
    assert shelf.item(CENTRE, 20).why == ["waiting"]
    assert shelf.read()
    assert [one.key for one in shelf.item(CENTRE, 20).clips] == [clip.key]
    shelf.world.pg.execute("DELETE FROM radio.recording")
    assert shelf.read()
    shelf.load(message(20), version="2")
    assert [one.key for one in shelf.item(CENTRE, 20).clips] == [clip.key]


def test_the_set_of_the_plan_that_is_shown_comes_first(shelf: Shelf) -> None:
    """After a release move, a recording keeps the name that the old plan gave it."""
    shelf.load(message(20))
    old, new = Made(19, 3), Made(18, 5)
    shelf.write([new], plan=NEXT_PLAN)
    assert shelf.read()
    assert shelf.item(CENTRE, 20).why == ["waiting"]
    pg = shelf.world.pg
    pg.execute(move_schema.SCHEMA, prepare=False)
    pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_edit")
    pg.execute("INSERT INTO radio.harvest_move VALUES(%s,%s,'{}','accepted')", (NEXT_PLAN, PLAN))
    assert shelf.read()
    assert [one.key for one in shelf.item(CENTRE, 20).clips] == [new.key]
    shelf.write([old])
    pg.execute("UPDATE radio.harvest_move SET phase='reverted'")
    assert shelf.read()
    assert [one.key for one in shelf.item(CENTRE, 20).clips] == [old.key]


def test_latest_clip_set_follows_the_original_recording(shelf: Shelf) -> None:
    shelf.load(message(20))
    pg = shelf.world.pg
    pg.execute(move_schema.SCHEMA, prepare=False)
    pg.execute("GRANT SELECT ON radio.harvest_move TO example_edit")
    third, fourth = digest("third"), digest("fourth")
    for parent, child in ((PLAN, NEXT_PLAN), (NEXT_PLAN, third), (third, fourth)):
        pg.execute("INSERT INTO radio.harvest_move VALUES(%s,%s,'{}','accepted')", (child, parent))
    latest, earlier = Made(19, 3), Made(18, 5)
    shelf.write([latest], plan=fourth)
    assert shelf.read()
    # The older set arrives later. Insertion order must not choose the winner.
    shelf.write([earlier], plan=third)
    assert shelf.read()
    assert [one.key for one in shelf.item(CENTRE, 20).clips] == [latest.key]
    pg.execute("UPDATE radio.harvest_move SET phase='reverted' WHERE plan=%s", (fourth,))
    assert shelf.read()
    assert [one.key for one in shelf.item(CENTRE, 20).clips] == [earlier.key]

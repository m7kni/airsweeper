"""One invented evening for the viewer's tests, made by code from a fixed seed.

Nothing here was heard on air. Radios, groups and places are named EX-something, positions lie in
the open sea around 0, 0, and every text is built from the word lists below.

The rows go through the real SQLite store and the real importer, so they have the shape that the
search copy has. EXPECTED states what the fixed cases must come to. It is written by hand and is
not computed, so that a test can compare the two.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random
from typing import Any

from airsweeper import listen_search, listen_store

SEED = 318
RATE = 2_400_000
PAGER, TRUNKED, SENSOR = 150_000_000, 450_000_000, 433_000_000
AUDIO = Path("/invented/audio")  # nothing is stored there

# In London the clocks went back at 01:00 UTC, so 01:00 to 02:00 local time happened twice.
CLOCK_CHANGE = datetime(2025, 10, 26, 1, tzinfo=UTC)
EMPTY_HOUR = datetime(2025, 10, 26, 2, tzinfo=UTC)  # no recording and no item for one hour

EXPECTED = {
    "pager messages": 330,
    "pager messages that failed": 15,
    "EX-101 ordinary items": 8,
    "EX-101 routine items": 26,
    "EX-U9 unknown signals": 9,
    "EX-TG7 frames": 133,
    "EX-TG7 calls": 104,
}

_THINGS = ("blue kettle", "paper boat", "spare ladder", "tin whistle", "green lamp", "wool hat")
_PLACES = ("EX-Hall", "EX-Harbour", "EX-Mill", "EX-Tower")


@dataclass
class Recording:
    """One hour or less from one receiver, and the rows that were decoded from it."""

    name: str
    receiver: str
    start: datetime
    centre: int
    minutes: int = 60
    late: bool = False  # loaded after all the others, although it is not the newest
    rows: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def source(self) -> dict[str, Any]:
        return {
            "path": f"/invented/recordings/{self.name}.iq",
            "uid": hashlib.sha256(f"invented {self.name}".encode()).hexdigest(),
            "radio": self.receiver,
            "hz": self.centre,
            "fs": RATE,
            "start": self.start.isoformat(),
            "seconds": self.minutes * 60,
        }

    def add(self, kind: str, mode: str, second: float, channel: int = 0, **row: Any) -> None:
        """Add a row at this many seconds into the recording, on a channel 12.5 kHz wide."""
        self.rows.append(
            (
                kind,
                {
                    "mode": mode,
                    "utc": (self.start + timedelta(seconds=second)).isoformat(),
                    "sample_offset": round(second * RATE),
                    "frequency_hz": self.centre + channel * 12_500,
                    "decoder": f"example-{mode}",
                    "decoder_version": "1",
                    **row,
                },
            )
        )

    def heard(self, mode: str, second: float, passed: bool | None = True, **row: Any) -> None:
        """Add a message, or a routine frame when "decoded" has no text."""
        if passed is not None:
            row |= {"passed": passed, "check": "example"}
        self.add("messages", mode, second, **row)


def _text(random: Random, number: int) -> str:
    return f"Test {number}: bring the {random.choice(_THINGS)} to {random.choice(_PLACES)}"


def _pagers(random: Random, first: Recording, second: Recording) -> None:
    """330 messages, of which every 22nd failed its check, and five pages without text."""
    for i in range(330):
        recording, second_ = (first, 5 + i * 17) if i < 200 else (second, 5 + (i - 200) * 25)
        page = {
            "address": f"EX-2{random.randrange(40):02}",
            "function": i % 4,
            "speed": (512, 1200, 2400)[i % 3],
            "text": _text(random, i),
        }
        recording.heard("pocsag", second_, i % 22 != 21, channel=i % 3, decoded=page, snr_db=12.5)
    for i in range(5):
        page = {"address": "EX-240", "function": 0, "speed": 1200, "type": "tone"}
        first.heard("pocsag", 3500 + i, channel=1, decoded=page)


def _trunked(random: Random, first: Recording, second: Recording) -> None:
    group: dict[str, Any] = {"talkgroup": "EX-TG7", "group": True}
    for i in range(104):  # a talkgroup with many calls
        length = None if i % 20 == 19 else round(random.uniform(1, 12), 1)
        first.add(
            "calls",
            "dmr",
            30 + i * 33,
            slot=1,
            code="CC 1",
            source=f"EX-1{10 + i % 10}",
            seconds=length,
            status="ok" if length else "no audio",
            file=f"ex-{i:03}.mp3" if length else None,
            snr_db=random.randrange(8, 40),
            **group,
        )
    for i in range(133):
        frame = {"type": "control", "source": f"EX-1{10 + i % 10}", **group}
        if i % 3:  # every third frame has no stored bytes
            frame["frame_hex"] = random.randbytes(12).hex()
        first.heard("dmr", 11 + i * 26, channel=1, decoded=frame, level_db=-60.5)

    other: dict[str, Any] = {"talkgroup": "EX-TG8", "group": True}
    for i in range(5):  # EX-101: five calls and three texts, then 26 routine frames
        second.add(
            "calls",
            "dmr",
            100 + i * 60,
            2,
            slot=2,
            source="EX-101",
            seconds=4,
            status="ok",
            **other,
        )
    for i in range(3):
        text = {"type": "text", "source": "EX-101", "text": _text(random, 1000 + i), **other}
        second.heard("dmr", 900 + i * 60, channel=2, decoded=text)
    for i in range(26):
        frame = {"type": "registration", "source": "EX-101", **other}
        second.heard("dmr", 1300 + i * 20, channel=2, decoded=frame)
    # Neighbours that a careless search would mix up with it.
    second.add("calls", "dmr", 2000, 2, slot=2, source="EX-10", seconds=3, status="ok", **other)
    second.add(
        "calls", "nxdn", 2100, 3, source="EX-101", seconds=3, status="ok", talkgroup="EX-TG7"
    )

    for i in range(6):
        second.add(
            "calls",
            "dmr",
            2200 + i * 30,
            4,
            slot=1,
            source=f"EX-13{i}",
            talkgroup="EX-TG9",
            seconds=None if i == 5 else 5,
            encrypted="yes",
            status="encrypted",
        )


def _checks(recording: Recording) -> None:
    """Frames and messages in every check state. Only a passed one may keep its bytes."""
    for i, passed in enumerate((True, False, None)):
        for j, text in enumerate(({"text": f"Example note {i}"}, {})):
            recording.heard("example", 200 + i * 10 + j, passed, decoded={"type": "state", **text})


def _copies(first: Recording, second: Recording) -> None:
    """The same three transmissions in two recordings that overlap."""
    for i in range(3):
        at = max(first.start, second.start) + timedelta(seconds=300 + i * 120)
        for recording, snr in ((first, 25), (second, 11)):
            offset = (at - recording.start).total_seconds()
            text = {"text": f"Heard twice {i}", "source": "EX-150"}
            recording.heard("dmr", offset, channel=5, decoded=text, snr_db=snr)


def _ties(recording: Recording) -> None:
    for i in range(6):
        recording.heard("example", 600, channel=i, decoded={"text": f"Same moment {i}"})


def _signals(recording: Recording) -> None:
    """Nine like each other, which nothing can read, and four that stand alone."""
    for i in range(13):
        grouped = {"group_id": "EX-U9", "symbol_rate": 1200} if i < 9 else {}
        recording.add(
            "observations",
            "unknown",
            50 + i * 90,
            i % 4,
            width_hz=9000 + i * 100,
            duration_s=0.5 if i % 4 else None,
            level_db=-70 + i,
            snr_db=5 + i * 3,
            modulation="fsk",
            **grouped,
        )


def _sensors(random: Random, recording: Recording) -> None:
    for i in range(24):
        name = {"scheme": "example-sensor", "value": f"EX-S{i % 2}"}
        recording.heard(
            "example-sensor",
            20 + i * 140,
            decoded={"type": "reading"},
            parties=[{**name, "role": "device"}],
            measurements=[
                {
                    "name": "temperature",
                    "value": random.randrange(5, 25),
                    "unit": "C",
                    "party": name,
                }
            ],
        )


def _positions(recording: Recording) -> None:
    for i in range(12):
        fix = {"source": "EX-120", "altitude": 0, "speed": i, "course": i * 30}
        place = {"latitude": i / 100, "longitude": -i / 100}
        recording.add(
            "positions", "aprs", 60 + i * 200, 8, passed=True, check="example", decoded=fix, **place
        )


def recordings() -> list[Recording]:
    """Everything, in the order it is loaded. Each call gives the same rows."""
    random = Random(SEED)
    at = lambda day, hour, minute=0: datetime(2025, 10, day, hour, minute, tzinfo=UTC)
    one, two = "EX-Receiver-1", "EX-Receiver-2"
    evening = Recording("evening", one, at(25, 22), PAGER)
    trunk = Recording("trunk", one, at(25, 23), TRUNKED)
    overlap = Recording("overlap", two, at(25, 23, 30), TRUNKED)
    change = Recording("clock-change", one, at(26, 0, 30), PAGER)
    morning = Recording("morning", one, at(26, 3), SENSOR)
    late = Recording("late", two, at(25, 22, 30), SENSOR, minutes=30, late=True)
    _pagers(random, evening, change)
    _trunked(random, trunk, overlap)
    _checks(overlap)
    _copies(trunk, overlap)
    _ties(change)
    _signals(morning)
    _sensors(random, morning)
    _positions(morning)
    for i in range(7):
        late.heard("example", 60 + i * 200, decoded={"text": f"Loaded late {i}"})
    return [evening, trunk, overlap, change, morning, late]


def stores(folder: Path, late: bool | None = None) -> Iterator[Path]:
    """Write one private SQLite store for each recording, or only for the late or the other ones."""
    for recording in recordings():
        if late in (None, recording.late):
            path = folder / f"{recording.name}.db"
            with listen_store.run(path, {}) as (db, run):
                listen_store.insert(db, run, AUDIO, recording.rows, recording.source)
            yield path


def fill(pg, folder: Path, late: bool | None = None) -> None:
    """Load the evening into a database with an empty "radio" schema.

    With late=False the late recording is left out. Call again with late=True to let it arrive.
    """
    listen_search.initialise(pg)
    for path in stores(folder, late):
        listen_search.sync(pg, path)
    pg.execute("ANALYZE")

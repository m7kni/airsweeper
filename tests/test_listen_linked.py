"""Listen reads files that the recorder cut from one reception as one stream."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli, sigmf
from airsweeper.listen import recordings
from airsweeper.listen.bank import channels
from airsweeper.listen.recordings import find, utc
from airsweeper.sigmf import Meta
from airsweeper.storage import Folder
from airsweeper.synth import hdlc
from airsweeper.synth.scene import START, write_scene

HZ = 440_000_000
RATE = 48000
LEAD = 12 * 8 * 40  # samples of opening flags, which the reader needs but does not date


def _packet(text: bytes) -> np.ndarray:
    frame = hdlc.frame(
        hdlc.ax25("APZTST", "TEST1", 3, 240, text if text[:1] == b"!" else b">" + text)
    )
    bits = np.concatenate([*[hdlc.FLAG] * 12, frame, *[hdlc.FLAG] * 3]).astype(np.uint8)
    return hdlc.bell202(np.random.default_rng(5), bits)


def _reception(seconds: float, packets: dict[float, bytes]) -> np.ndarray:
    """Noise with a packet whose checked frame is centred on each time."""
    rng = np.random.default_rng(3)
    size = round(seconds * RATE)
    iq = 0.02 * (rng.normal(size=size) + 1j * rng.normal(size=size))
    for at, text in packets.items():
        burst = _packet(text)
        first = round(at * RATE) - (LEAD + burst.size) // 2
        iq[first : first + burst.size] += burst
    return iq.astype(np.complex64)


def _files(folder: Path, iq: np.ndarray, seconds: float, *, linked: bool = True) -> list[Meta]:
    metas: list[Meta] = []
    step = round(seconds * RATE)
    for first in range(0, iq.size, step):
        start = utc(START) + recordings.timedelta(seconds=first / RATE)
        name = f"part{first // step}"
        meta = write_scene(
            folder, name, iq[first : first + step], HZ, RATE, start=start.isoformat()
        )
        if linked and metas:
            meta = replace(meta, follows=metas[-1].name)
            sigmf.write_meta(folder, meta)
        metas.append(meta)
    return metas


def _listen(folder: Path, code: int = 0) -> list[tuple[str, int, str]]:
    """File, sample offset and text of each packet, in time order."""
    database = folder / "private" / "listen.db"
    args = ["listen", "440", "--data", str(folder), "--out", str(database.parent)]
    args += ["--database", str(database), "--mode", "ax25", "--save-data"]
    assert cli.main(args) == code
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute(
            """SELECT r.path,m.fields,m.raw FROM messages m JOIN recordings r ON r.id=m.recording
            WHERE passed=1 ORDER BY m.utc"""
        ).fetchall()
    return [
        (Path(path).name.split(".")[0], json.loads(fields)["sample_offset"], raw[-5:].decode())
        for path, fields, raw in rows
    ]


def test_packet_across_the_join_is_read_once(tmp_path: Path) -> None:
    iq = _reception(9, {1: b"first", 3: b"cross", 4.5: b"third", 7: b"fifth"})
    _files(tmp_path / "recordings", iq, 3)
    found = _listen(tmp_path)
    assert [(file, text) for file, _, text in found] == [
        ("part0", "first"),
        ("part0", "cross"),
        ("part1", "third"),
        ("part2", "fifth"),
    ]
    for (_, offset, _), middle in zip(found, (1, 3, 1.5, 1), strict=True):
        assert (middle - 0.25) * RATE < offset < middle * RATE
    assert _listen(tmp_path) == found


def test_files_without_a_link_stay_apart(tmp_path: Path) -> None:
    iq = _reception(6, {1: b"first", 3: b"cross", 4.5: b"third"})
    _files(tmp_path / "recordings", iq, 3, linked=False)
    assert [(file, text) for file, _, text in _listen(tmp_path)] == [
        ("part0", "first"),
        ("part1", "third"),
    ]


def test_a_stream_stops_at_the_memory_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recordings, "STREAM_SAMPLES", 6 * RATE)
    _files(tmp_path / "recordings", _reception(12, {}), 3)
    found = [cut for cut, _ in find(Folder(tmp_path), [], [HZ], None, None, channel_rate=RATE)]
    assert [[file.name for file in cut.files] for cut in found] == [
        ["part0", "part1"],
        ["part2", "part3"],
    ]


def test_a_new_file_completes_the_last_packet(tmp_path: Path) -> None:
    iq = _reception(6, {1: b"first", 3: b"cross"})
    folder = tmp_path / "recordings"
    _files(folder, iq[: 3 * RATE], 3)
    assert [text for *_, text in _listen(tmp_path)] == ["first"]
    _files(folder, iq, 3)
    assert [text for *_, text in _listen(tmp_path)] == ["first", "cross"]


def test_a_stream_replaces_what_its_files_gave_alone(tmp_path: Path) -> None:
    iq = _reception(6, {1: b"first", 3: b"cross", 4.5: b"third"})
    folder = tmp_path / "recordings"
    _files(folder, iq, 3, linked=False)
    assert len(_listen(tmp_path)) == 2
    _files(folder, iq, 3)
    found = _listen(tmp_path)
    assert [text for *_, text in found] == ["first", "cross", "third"]
    with closing(sqlite3.connect(tmp_path / "private" / "listen.db")) as db:
        assert db.execute("SELECT count(*) FROM progress").fetchone() == (1,)
    # The recorder can delete one file to make room. Nothing that was read may go with it.
    for path in folder.glob("part1*"):
        path.rename(tmp_path / path.name)
    assert _listen(tmp_path) == found
    for path in folder.glob("part0*"):
        path.rename(tmp_path / f"gone-{path.name}")
    for path in tmp_path.glob("part1*"):
        path.rename(folder / path.name)
    assert _listen(tmp_path) == found


def test_loose_reports_follow_a_growing_stream(tmp_path: Path) -> None:
    position = b"!0000.00N/00000.00E-"
    iq = _reception(6, {1: position, 3: position, 4.5: position})
    out = tmp_path / "loose"
    args = ["listen", "440", "--data", str(tmp_path), "--out", str(out), "--mode", "aprs"]
    for size, expected in ((3, 1), (6, 3)):
        _files(tmp_path / "recordings", iq[: size * RATE], 3)
        assert cli.main(args) == 0
        assert len((out / "positions.jsonl").read_text().splitlines()) == expected


@pytest.mark.parametrize("database", [True, False])
def test_a_moving_stream_keeps_old_results_and_counts_none_twice(
    tmp_path: Path, database: bool
) -> None:
    """The recorder deletes the oldest file while it adds the next."""
    position = b"!0000.00N/00000.00E-"
    iq = _reception(9, {1: position, 3: position, 4.5: position, 7: position})
    folder, out = tmp_path / "recordings", tmp_path / "private"
    args = ["listen", "440", "--data", str(tmp_path), "--out", str(out), "--mode", "aprs"]
    if database:
        args += ["--database", str(out / "listen.db"), "--save-data"]

    def count() -> int:
        assert cli.main(args) == 0
        if not database:
            return len((out / "positions.jsonl").read_text().splitlines())
        with closing(sqlite3.connect(out / "listen.db")) as db:
            return db.execute("SELECT count(*) FROM positions").fetchone()[0]

    _files(folder, iq[: 6 * RATE], 3)
    assert count() == 3
    times = {path: path.stat() for path in folder.iterdir()}
    _files(folder, iq, 3)
    for path, info in times.items():
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    for path in folder.glob("part0*"):
        path.rename(tmp_path / path.name)
    assert count() == 4
    assert count() == 4


def test_loose_reports_from_before_streams_are_replaced(tmp_path: Path) -> None:
    position = b"!0000.00N/00000.00E-"
    iq = _reception(6, {1: position, 3: position, 4.5: position})
    out = tmp_path / "loose"
    args = ["listen", "440", "--data", str(tmp_path), "--out", str(out), "--mode", "aprs"]
    first, second = _files(tmp_path / "recordings", iq, 3, linked=False)
    assert cli.main(args) == 0
    state = out / ".listen.jsonl"
    old = [json.loads(line)[:4] for line in state.read_text().splitlines()]
    state.write_text("".join(json.dumps(line) + "\n" for line in old))
    # Only the sidecar changes: new samples would be another input with a key of its own.
    sigmf.write_meta(tmp_path / "recordings", replace(second, follows=first.name))
    assert cli.main(args) == 0
    assert len((out / "positions.jsonl").read_text().splitlines()) == 3


def test_a_damaged_file_does_not_hide_its_neighbours(tmp_path: Path) -> None:
    iq = _reception(9, {1: b"first", 4.5: b"third", 7: b"fifth"})
    metas = _files(tmp_path / "recordings", iq, 3)
    data = tmp_path / "recordings" / metas[1].file
    data.write_bytes(data.read_bytes()[: RATE * 4])
    found = _listen(tmp_path, code=1)
    assert [(file, text) for file, _, text in found] == [("part0", "first"), ("part2", "fifth")]


@pytest.mark.parametrize("change", ["gap", "centre", "late", "cropped"])
def test_only_files_without_a_break_are_joined(tmp_path: Path, change: str) -> None:
    folder = Folder(tmp_path)
    first, second = _files(folder.recordings, _reception(4, {}), 2)
    before = None
    if change == "gap":
        sigmf.write_meta(folder.recordings, replace(second, gaps=((0, 5),)))
    elif change == "centre":
        sigmf.write_meta(folder.recordings, replace(second, centre_hz=HZ + 1000))
    elif change == "late":
        start = utc(second.start) + recordings.timedelta(seconds=1)
        sigmf.write_meta(folder.recordings, replace(second, start=start.isoformat()))
    else:
        before = utc(first.start) + recordings.timedelta(seconds=1.5)
    cuts = [cut for cut, _ in find(folder, [], [HZ], None, before, channel_rate=RATE)]
    assert len(cuts) == (1 if change == "cropped" else 2)
    assert all(len(cut.files) == 1 for cut in cuts)


def test_a_link_leads_to_another_folder_unless_there_are_copies(tmp_path: Path) -> None:
    folder = Folder(tmp_path / "data")
    (tmp_path / "data").mkdir()
    made = [tmp_path / name for name in ("one", "two", "copy")]
    for path in made:
        _files(path, _reception(2, {}), 1)
    for path, part in ((made[0], "part1"), (made[1], "part0")):
        for file in path.glob(f"{part}*"):
            file.rename(tmp_path / f"{path.name}-{file.name}")

    def read(*paths: Path) -> list[list[str]]:
        cuts = [cut for cut, _ in find(folder, paths, [HZ], None, None, channel_rate=RATE)]
        return sorted([file.data.parent.name for file in cut.files] for cut in cuts)

    assert read(*made[:2]) == [["one", "two"]]
    assert read(*made) == [["copy", "copy"], ["one"], ["two"]]


def test_linked_samples_equal_one_recording(tmp_path: Path) -> None:
    iq = _reception(4, {2: b"cross"})
    parts, whole = Folder(tmp_path / "parts"), Folder(tmp_path / "whole")
    _files(parts.recordings, iq, 1)
    _files(whole.recordings, iq, 4)

    def read(folder: Folder) -> np.ndarray:
        [(cut, wanted)] = find(folder, [], [HZ], None, None, channel_rate=RATE)
        return np.concatenate(list(channels(cut, wanted, 1)), axis=1)

    np.testing.assert_allclose(read(parts), read(whole), atol=1e-4)

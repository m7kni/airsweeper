"""Invented frame payloads and error counts, with no audio or speech decoder."""

import sqlite3
from contextlib import closing

import pytest

from airsweeper import cli, listen_store
from airsweeper.listen import frames


def _capture(folder, receiver, first, fade, *, mode=1, encrypted=False):
    name = f"{receiver}.mp3"
    path = folder / name
    path.write_bytes(b"")
    data = bytearray(frames.HEADER.pack(mode, 0, 12 * 160))
    for n in range(first, first + 12):
        bad = n in fade
        data.extend(bytes([int(bad), 5 if bad else 0, n ^ (0xF0 if bad else 0)]) + bytes(6))
    frames.attach(path, bytes(data))
    return "calls", {
        "recording": receiver,
        "receiver": receiver,
        "mode": "dmr",
        "frequency_hz": 440000000,
        "slot": 1,
        "source": "21",
        "destination": "31",
        "group": True,
        "status": "audio",
        "utc": f"2025-01-01T00:00:00.{first * 20:03d}Z",
        "seconds": 0.24,
        "file": name,
        "encrypted": encrypted,
        "snr_db": 15 - first,
    }


def _args(folder, *, mode=1, encrypted=False):
    path = folder / "listen.db"
    rows = [
        _capture(folder, "first", 0, range(4, 8), encrypted=encrypted),
        _capture(folder, "second", 1, range(8, 12), mode=mode, encrypted=encrypted),
    ]
    with listen_store.run(path, {}) as (db, run):
        listen_store.write(db, run, folder, rows)
    args = ["listen", "conversations", "--database", str(path)]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        [(key,)] = db.execute(
            "SELECT event_key FROM calls c JOIN conversation_members m ON m.call=c.id WHERE m.copy_of IS NULL"
        )
    return [*args, "--vote", key, "--output", str(folder / "vote.mbe")]


@pytest.mark.parametrize("encrypted", [False, None])
def test_vote_complementary_fades(tmp_path, encrypted):
    args = _args(tmp_path, encrypted=encrypted)
    originals = {p: p.read_bytes() for p in tmp_path.glob("*.mp3")}
    assert cli.main(args) == 0
    chosen = list(frames.records((tmp_path / "vote.mbe").read_bytes()))
    assert [(r.sample, r.length) for r in chosen] == [(n * 160, 160) for n in range(12)]

    def errors(rows, first):
        return sum((row.bits[0] ^ n).bit_count() for n, row in enumerate(rows, first))

    assert errors(chosen, 0) == 0
    for n, name in enumerate(("first", "second")):
        path = tmp_path / f"{name}.mp3"
        assert errors(frames.read(path), n) == 16
        assert path.read_bytes() == originals[path]


def test_vote_preserves_trim_and_uses_c0_only_for_ties():
    primary = frames.Frame(2450, 0, 32, 100, 2, 3, bytes(7))
    tied = frames.Frame(2450, 0, 0, 160, 1, 3, b"a" * 7)
    worse = frames.Frame(2450, 0, 0, 160, 0, 4, b"b" * 7)
    data = frames.vote([primary], [(-32, [tied]), (-32, [worse])])
    assert list(frames.records(data)) == [frames.Frame(2450, 0, 32, 100, 1, 3, tied.bits)]
    with pytest.raises(ValueError, match="aligned"):
        frames.vote([primary], [(-31, [tied])])


def test_vote_rejects_different_codecs(tmp_path):
    args = _args(tmp_path, mode=2)
    with pytest.raises(SystemExit, match="2"):
        cli.main(args)
    assert not (tmp_path / "vote.mbe").exists()

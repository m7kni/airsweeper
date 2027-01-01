"""Exercise private pass archive validation and media publication boundaries."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import warnings
import zipfile
from contextlib import closing
from dataclasses import dataclass
from types import SimpleNamespace
from typing import cast

import pytest

from airsweeper.harvest import checkpoint, decode, pass_exchange, progress

SETTINGS = "a" * 64
SOURCE = "b" * 64
INDEX = 1


@dataclass(frozen=True)
class FakeRequest:
    decoder: str = "observe"
    tuning: str = "tune"


REQUESTS = (FakeRequest(),)


def identity(*, index=INDEX, seconds=1.0, padding=0):
    return (json.dumps([SETTINGS, SOURCE, index, seconds]) + " " * padding).encode()


def row(data):
    return json.dumps(data).encode()


def write_zip(path, members, *, compression=zipfile.ZIP_STORED):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(path, "w", compression=compression) as archive:
            for name, data in members:
                archive.writestr(name, data)


def mark_encrypted(path, name):
    data = bytearray(path.read_bytes())
    needle = name.encode()
    position = 0
    while (index := data.find(needle, position)) >= 0:
        for signature, offset, header in (
            (b"PK\x03\x04", 6, 30),
            (b"PK\x01\x02", 8, 46),
        ):
            start = index - header
            if start >= 0 and data[start : start + 4] == signature:
                data[start + offset] |= 1
        position = index + 1
    path.write_bytes(data)


def exchange(tmp_path, *, floor_bytes=0):
    root = tmp_path / "exchange"
    root.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    progress.write(staging / "settings.json", {"key": SETTINGS})
    target = tmp_path / "results" / "p" / "1" / "1"
    progress.write(
        root / "attempt.json",
        {"target": str(target), "settings": {"floor_bytes": floor_bytes}},
    )
    archive = pass_exchange.location(target, 7, INDEX, 3)
    archive.parent.mkdir(mode=0o700, parents=True)
    return root, staging, archive


def answer(root, archive, *, index=INDEX, digest=None):
    if digest is None:
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    progress.write(
        root / "answer.json",
        {"part": index, "artifact": 7, "generation": 3, "digest": digest},
    )


def receive(root, staging, *, index=INDEX, neighbours=None):
    work = SimpleNamespace(requests=REQUESTS)
    if neighbours is None:
        neighbours = SimpleNamespace(traces={}, remaining=0, needed=set())
    return pass_exchange.receive(root, staging, work, index, 2, SOURCE, neighbours, None)


def test_receive_restores_valid_archive(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("row/0/0", row({})),
            ("audio/media.wav", b"invented audio"),
        ],
    )
    answer(root, archive)
    rows, errors, seconds, digest, source = receive(root, staging)
    assert errors == {} and seconds == 1.0 and digest is None and source == SOURCE
    assert (REQUESTS[0], 0) in rows
    assert (staging / "audio" / "media.wav").read_bytes() == b"invented audio"


def test_receive_rejects_compressed_member(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("audio/media.wav", b"invented audio" * 100),
        ],
        compression=zipfile.ZIP_DEFLATED,
    )
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass member"):
        receive(root, staging)


def test_receive_rejects_encrypted_member(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("audio/media.wav", b"invented audio"),
        ],
    )
    mark_encrypted(archive, "audio/media.wav")
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass member"):
        receive(root, staging)


def test_receive_rejects_duplicate_member(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("audio/media.wav", b"invented audio"),
            ("audio/media.wav", b"invented audio"),
        ],
    )
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass member"):
        receive(root, staging)


@pytest.mark.parametrize("name", ["audio/..", "audio/.", "audio/sub/media.wav", "audio/a\\b"])
def test_receive_rejects_invalid_audio_name(tmp_path, name):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            (name, b"invented audio"),
        ],
    )
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass media"):
        receive(root, staging)


def test_receive_rejects_oversized_identity(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity(padding=5000)),
            ("row/0/0", row({})),
        ],
    )
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass member"):
        receive(root, staging)


def test_receive_rejects_oversized_row(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("row/0/0", row({"protocol": "x" * (8 << 20)})),
        ],
    )
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass member"):
        receive(root, staging)


def test_receive_enforces_audio_extraction_floor(tmp_path, monkeypatch):
    root, staging, archive = exchange(tmp_path, floor_bytes=1)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("audio/media.wav", b"invented audio" * 100),
        ],
    )
    answer(root, archive)
    real = pass_exchange.shutil.disk_usage

    def usage(path):
        if (staging / "audio").exists():
            return SimpleNamespace(free=0)
        return real(path)

    monkeypatch.setattr(pass_exchange.shutil, "disk_usage", usage)
    with pytest.raises(OSError, match="pass disk floor"):
        receive(root, staging)
    assert not (staging / "audio" / "media.wav").exists()


def test_receive_retries_matching_media_and_rejects_linked_destination(tmp_path):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("audio/media.wav", b"invented audio"),
        ],
    )
    answer(root, archive)
    receive(root, staging)
    receive(root, staging)
    assert (staging / "audio" / "media.wav").read_bytes() == b"invented audio"

    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"invented audio")
    target = staging / "audio" / "media.wav"
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(ValueError, match="pass media collision"):
        receive(root, staging)
    assert outside.read_bytes() == b"invented audio"


@pytest.mark.parametrize(
    "data",
    [
        {"output": [["calls", {"file": "../outside.wav"}]]},
        {"output": [["observations", {"decoded": {"file": "../outside.wav"}}]]},
        {"cuts": [{"name": "../outside"}]},
        {"cuts": [{"name": "segment", "sigmf": True}]},
    ],
)
def test_receive_rejects_invalid_row_paths(tmp_path, data):
    root, staging, archive = exchange(tmp_path)
    write_zip(
        archive,
        [
            ("identity", identity()),
            ("row/0/0", row(data)),
        ],
    )
    answer(root, archive)
    with pytest.raises(ValueError):
        receive(root, staging)


def test_receive_rejects_linked_archive(tmp_path):
    root, staging, archive = exchange(tmp_path)
    real = tmp_path / "real.zip"
    write_zip(real, [("identity", identity())])
    archive.symlink_to(real)
    answer(root, archive)
    with pytest.raises(ValueError, match="invalid pass link"):
        receive(root, staging)


def checkpoint_tables(root):
    with closing(sqlite3.connect(root / "windows.db")) as db, db:
        db.execute(
            "create table if not exists batches(key text primary key, result text) without rowid"
        )
        db.execute(
            "create table if not exists passes(id integer primary key, seconds real, digest text, source text)"
        )
        db.execute(
            "create table if not exists results(part integer, request integer, minute integer, data text, media text)"
        )


def checkpoint_work(folder):
    return SimpleNamespace(
        folder=folder,
        path=folder / "recording.sigmf-meta",
        stamp="stamp",
        meta="meta",
        requests=REQUESTS,
        gated=False,
        audit=0,
        retain=True,
        protected=(),
        cache_types=(),
        cache_limit=0,
        checkpoint=True,
        saved=False,
    )


@pytest.mark.parametrize(
    "result",
    [
        decode.Result(output=[("calls", {"file": "../outside.wav"})]),
        decode.Result(output=[("observations", {"decoded": {"file": "../outside.wav"}})]),
        decode.Result(cuts=[{"name": "../outside", "sigmf": True}]),
    ],
)
def test_checkpoint_rejects_invalid_media_names(tmp_path, result):
    work = checkpoint_work(tmp_path)
    with checkpoint.staging(work) as root:
        checkpoint_tables(root)
        (root / "audio").mkdir(mode=0o700, exist_ok=True)
        (root / "outside.wav").write_bytes(b"outside")
        (root / "outside.sigmf-meta").write_bytes(b"outside")
        (root / "outside.sigmf-data.zst").write_bytes(b"outside")
        with pytest.raises(ValueError, match="invalid pass media"):
            checkpoint.save_pass(1, work, {(REQUESTS[0], 0): result}, 1.0, "digest")


def test_checkpoint_rejects_linked_media(tmp_path):
    work = checkpoint_work(tmp_path)
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"invented outside")
    with checkpoint.staging(work) as root:
        checkpoint_tables(root)
        audio = root / "audio"
        audio.mkdir(mode=0o700, exist_ok=True)
        (audio / "media.wav").symlink_to(outside)
        result = decode.Result(output=[("calls", {"file": "media.wav"})])
        with pytest.raises(ValueError, match="invalid pass media"):
            checkpoint.save_pass(1, work, {(REQUESTS[0], 0): result}, 1.0, "digest")
    assert not checkpoint.valid(
        audio / "media.wav", hashlib.sha256(b"invented outside").hexdigest()
    )


def test_publish_rejects_invalid_group_and_name(tmp_path):
    staging = tmp_path / "staging"
    folder = tmp_path / "work"
    (staging / "audio").mkdir(parents=True)
    (staging / "other").mkdir()
    folder.mkdir()
    (staging / "audio" / "media.wav").write_bytes(b"invented")
    (staging / "other" / "media.wav").write_bytes(b"invented")
    with pytest.raises(ValueError):
        decode.publish(staging, folder, "other", "media.wav")
    with pytest.raises(ValueError):
        decode.publish(staging, folder, "audio", "../outside.wav")
    assert not (tmp_path / "outside.wav").exists()


def test_publish_rejects_linked_folder_and_source(tmp_path):
    staging = tmp_path / "staging"
    folder = tmp_path / "work"
    outside = tmp_path / "outside"
    (staging / "audio").mkdir(parents=True)
    folder.mkdir()
    outside.mkdir()
    source = staging / "audio" / "media.wav"
    source.write_bytes(b"invented")

    (folder / "audio").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="invalid retained file"):
        decode.publish(staging, folder, "audio", "media.wav")
    assert not (outside / "media.wav").exists()
    (folder / "audio").unlink()

    host = tmp_path / "host.wav"
    host.write_bytes(b"invented host")
    source.unlink()
    source.symlink_to(host)
    with pytest.raises(ValueError, match="invalid retained file"):
        decode.publish(staging, folder, "audio", "media.wav")
    assert not (folder / "audio" / "media.wav").exists()


def test_publish_pair_rejects_invalid_name_and_linked_source(tmp_path):
    staging = tmp_path / "staging"
    folder = tmp_path / "work"
    (staging / "intervals").mkdir(parents=True)
    folder.mkdir()
    (folder / "intervals").mkdir()
    work = cast("decode.Work", SimpleNamespace(folder=folder, cache_limit=1 << 20))
    (staging / "outside.sigmf-meta").write_bytes(b"meta")
    (staging / "outside.sigmf-data.zst").write_bytes(b"data")
    with pytest.raises(ValueError):
        decode.publish_pair(staging, work, {"name": "../outside", "sigmf": True})
    assert not (folder / "outside.sigmf-meta").exists()

    host = tmp_path / "host.meta"
    host.write_bytes(b"host")
    name = "segment"
    (staging / "intervals" / f"{name}.sigmf-meta").symlink_to(host)
    (staging / "intervals" / f"{name}.sigmf-data.zst").write_bytes(b"data")
    with pytest.raises(ValueError, match="invalid retained file"):
        decode.publish_pair(staging, work, {"name": name, "sigmf": True})
    assert not (folder / "intervals" / f"{name}.sigmf-meta").exists()

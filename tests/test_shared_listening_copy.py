"""Enhance existing shared SQLite exports without writing to sealed results."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from airsweeper import cli, listen_store
from airsweeper import listen_enhance as enhance
from airsweeper.harvest import bundles, store


def shared_fixture(folder):
    root, page = folder / "results", folder / "page.db"
    legacy, attempt = root / "legacy", root / ("a" * 64) / "1" / "1"
    for result in (legacy, attempt):
        result.mkdir(parents=True, mode=0o700)
        (result / "audio").mkdir(mode=0o700)
    page.touch(mode=0o600)
    # This is the on-disk contract of listen enhance --shared. Include an
    # encrypted row with a path to exercise the consumer's own privacy check.
    with closing(sqlite3.connect(page)) as db, db:
        db.executescript("""PRAGMA user_version=1;
            CREATE TABLE feed(refreshed TEXT);
            CREATE TABLE calls(protocol,status,encrypted,mp3,cleaned);""")
        for result, name, marker, encrypted in (
            (legacy, "same.mp3", b"legacy-original", False),
            (legacy, "missing.mp3", b"missing-original", False),
            (legacy, "alias.mp3", b"alias-original", False),
            (attempt, "same.mp3", b"overlay-original", False),
            (attempt, "protected.mp3", b"protected-original", True),
            (attempt, "same.listening.mp3", b"sealed-sibling", False),
        ):
            clip = result / "audio" / name
            clip.write_bytes(marker)
            db.execute(
                "INSERT INTO calls VALUES('airband-am','audio',?,?,0)", (encrypted, str(clip))
            )
    (legacy / "audio/missing.mp3").unlink()
    alias = legacy / "audio/alias.mp3"
    alias.unlink()
    alias.symlink_to(legacy / "audio/same.mp3")
    with listen_store.run(attempt / "harvest.db", {}) as (db, _):
        db.executescript(store.SCHEMA)
    bundles.seal(attempt)
    digest = bundles.sha(attempt / "manifest.json")
    return SimpleNamespace(root=root, page=page, legacy=legacy, attempt=attempt, digest=digest)


def marker_model(folder, patch):
    model = folder / "weights.onnx"
    model.write_bytes(b"model")
    patch.setattr(enhance, "SIZE", 5)
    patch.setattr(enhance, "SHA256", hashlib.sha256(b"model").hexdigest())

    def read(stream, dtype):
        return np.frombuffer(stream.read(), dtype=np.uint8), 8000

    def write(name, data, rate, **_):
        Path(name).write_bytes(b"copy:" + data.tobytes())

    patch.setattr(
        enhance,
        "import_module",
        lambda _: SimpleNamespace(read=read, write=write, enhance=lambda data, *_args, **_kw: data),
    )

    def batch(command, *, input, check):
        return SimpleNamespace(returncode=enhance._batch(Path(command[-1]), json.loads(input)))

    patch.setattr(enhance.subprocess, "run", batch)
    return ["listen", "enhance", "--model", str(model)]


@contextmanager
def read_only(root):
    paths = [root, *root.rglob("*")]
    modes = [(path, path.stat().st_mode & 0o777) for path in paths if not path.is_symlink()]
    try:
        for path, mode in reversed(modes):
            path.chmod(mode & ~0o222)
        yield
    finally:
        for path, mode in modes:
            path.chmod(mode)


def test_shared_listening_copy(tmp_path, monkeypatch):
    data = shared_fixture(tmp_path)
    argv = marker_model(tmp_path, monkeypatch)
    copies = tmp_path / "copies"
    copies.mkdir(mode=0o700)
    source = ["--shared", str(data.page), "--results", str(data.root)]
    args = [*argv, *source, "--copies", str(copies)]
    before = data.page.read_bytes()
    with read_only(data.root):
        bundles.verify(data.attempt, data.digest)
        assert cli.main(args) == 0
        assert {p.read_bytes() for p in copies.iterdir()} == {
            b"copy:legacy-original",
            b"copy:overlay-original",
        }
        assert all(p.stat().st_mode & 0o077 == 0 for p in copies.iterdir())
        for result, marker in (
            (data.legacy, b"legacy-original"),
            (data.attempt, b"overlay-original"),
        ):
            original = result / "audio/same.mp3"
            copy = enhance.listening_copy(original, copies)
            assert copy and copy.read_bytes() == b"copy:" + marker
            assert original.read_bytes() == marker
        assert cli.main(args) == 0
        bundles.verify(data.attempt, data.digest)
    assert data.page.read_bytes() == before

    original = data.attempt / "audio/same.mp3"
    overlay = next(p for p in copies.iterdir() if p.read_bytes() == b"copy:overlay-original")
    legacy = next(p for p in copies.iterdir() if p != overlay)
    overlay.chmod(0o644)
    assert enhance.listening_copy(original, copies) is None
    overlay.unlink()
    overlay.symlink_to(legacy)
    assert enhance.listening_copy(original, copies) is None
    overlay.unlink()
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    link = tmp_path / "linked"
    link.symlink_to(copies, target_is_directory=True)
    for directory in (public, link, data.attempt):
        assert cli.main([*argv, *source, "--copies", str(directory)]) == 1

    ordinary = tmp_path / "ordinary"
    ordinary.mkdir(mode=0o700)
    clip = ordinary / "ordinary.mp3"
    clip.write_bytes(b"ordinary-original")
    report = ordinary / "calls.jsonl"
    row = {"mode": "airband-am", "status": "audio", "file": clip.name}
    report.write_text(json.dumps(row) + "\n")
    assert cli.main([*argv, "--out", str(ordinary)]) == 0
    assert clip.with_suffix(".listening.mp3").read_bytes() == b"copy:ordinary-original"
    assert clip.read_bytes() == b"ordinary-original" and json.loads(report.read_text()) == row
    bundles.verify(data.attempt, data.digest)

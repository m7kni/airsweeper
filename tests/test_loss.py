"""Exercise disk pressure on invented recordings only."""

import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.config import load
from airsweeper.loss import report
from airsweeper.reclaim import remove_oldest
from airsweeper.sigmf import Reader, meta_path, read_meta
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import make_survey
from airsweeper.viewer.build_clips import build
from tests.test_retention import _ready, _source_files


def _pressure(folder: Folder, catalogue: Catalogue) -> int:
    folder.config.write_text(
        "[storage]\ndelete_oldest=true\nrequire_loss_report=true\nlimit_gb=0.001\nreserve_gb=0\n"
    )
    return remove_oldest(folder, load(folder.config), catalogue, wanted=2_000_000)


def test_missing_evidence_keeps_original(tmp_path: Path) -> None:
    folder = _ready(tmp_path)
    before = _source_files(folder)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        assert _pressure(folder, catalogue) == 0
        assert catalogue.rows("SELECT state FROM recording")[0]["state"] == "done"
    assert _source_files(folder) == before


def _complete(tmp_path: Path) -> Folder:
    folder = _ready(tmp_path)
    path = meta_path(folder.recordings, "first")
    meta = read_meta(path)
    with Reader(folder.recordings, meta) as reader:
        make_survey(reader).save(survey_path(folder.root, meta.name))
    build(folder.root, meta.name, UUID(int=1), folder.root / "clips" / meta.name, 0, 8000)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(folder.root),
                "--channel",
                "100025000:15000:observe",
                "--retain",
                "--cache-type",
                "observe",
                "--cache-mb",
                "5",
                str(path),
            ]
        )
        == 0
    )
    return folder


def _call(db: sqlite3.Connection, path: Path) -> None:
    db.execute(
        "INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,encrypted,mp3,fields) "
        "VALUES('example',1,1,'2000-01-01',100025000,'nfm',0,?,'{}')",
        (str(path),),
    )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg encodes the invented call")
def test_call_must_play(tmp_path: Path) -> None:
    folder = _complete(tmp_path)
    audio = folder.root / "audio" / "example.mp3"
    audio.parent.mkdir(exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            "8000",
            "-ac",
            "1",
            "-i",
            "pipe:0",
            str(audio),
        ],
        input=bytes(16000),
        check=True,
        timeout=15,
    )
    with closing(sqlite3.connect(folder.root / "harvest.db")) as db, db:
        _call(db, audio)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        result = report(folder, catalogue.db, 1)
        assert result.passed and result.calls == 1
        audio.write_bytes(b"broken")
        assert _pressure(folder, catalogue) == 0
        assert list(folder.recordings.glob("*.zst"))


def _snapshot(root: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "problem",
    [
        "",
        "clip",
        "linked-clip",
        "unsealed",
        "spectrum",
        "slice",
        "mismatch",
        "job",
        "reader",
        "call",
        "stale",
        "replay",
        "build",
    ],
)
def test_loss_report_and_pressure(tmp_path: Path, problem: str) -> None:
    folder = _complete(tmp_path)
    root = folder.root
    if problem == "clip":
        next((root / "clips").rglob("*.zst")).unlink()
    elif problem == "linked-clip":
        clip = next((root / "clips").rglob("*.zst"))
        clip.symlink_to(clip.rename(tmp_path / "copy.zst"))
    elif problem == "unsealed":
        index = next((root / "clips").rglob("clips.db"))
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("PRAGMA user_version=9")
    elif problem == "spectrum":
        next(root.rglob("tiles.bin")).write_bytes(b"broken")
    elif problem == "slice":
        next((root / "intervals").glob("*.zst")).write_bytes(b"broken")
    elif problem == "mismatch":
        # The saved payload still passes its digest, but no longer matches a fresh cut.
        side = next((root / "intervals").glob("*.sigmf-meta"))
        document = json.loads(side.read_bytes())
        document["global"]["airsweeper:scale"] *= 2
        side.write_text(json.dumps(document))
    elif problem == "stale":
        meta_path(folder.recordings, "first").touch()
    elif problem:
        with closing(sqlite3.connect(root / "harvest.db")) as db, db:
            if problem == "job":
                db.execute("UPDATE work SET state='error'")
            elif problem == "reader":
                db.execute("UPDATE work SET version=0")
            elif problem == "replay":
                db.execute("UPDATE interval_work SET state='error'")
            elif problem == "build":
                db.execute("UPDATE interval_work SET build='old'")
            else:
                _call(db, root / "audio" / "missing.mp3")
    before = _source_files(folder)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        original = _snapshot(root)
        result = report(folder, catalogue.db, 1)
        assert _snapshot(root) == original
        assert result.passed == (not problem), result
        if problem in {"reader", "build"}:
            assert "observe" in result.changed_readers
        assert _pressure(folder, catalogue) == int(not problem)
    if problem:
        assert _source_files(folder) == before
    else:
        assert not list(folder.recordings.glob("*.zst"))
        assert read_meta(meta_path(folder.recordings, "first")).removed


def test_loss_without_search_extra(tmp_path: Path) -> None:
    folder = _complete(tmp_path)
    original = _source_files(folder)
    # A new interpreter has not yet imported the viewer used to build the fixture.
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import runpy, sys
from contextlib import closing
from pathlib import Path

for module in ('psycopg', 'psycopg_pool', 'tiktoken'):
    sys.modules[module] = None
from airsweeper.catalogue import Catalogue
from airsweeper.config import Config, Storage
from airsweeper.reclaim import remove_oldest
from airsweeper.storage import Folder

folder = Folder(Path(sys.argv[1]))
try:
    runpy.run_module('airsweeper.loss', run_name='__main__')
except SystemExit as exit:
    assert exit.code == 0
else:
    raise AssertionError('preview did not finish')
next((folder.root / 'clips').rglob('*.zst')).unlink()
settings = Storage(delete_oldest=True, require_loss_report=True, limit_gb=0.001)
with closing(Catalogue(folder.catalogue)) as catalogue:
    assert remove_oldest(folder, Config(storage=settings), catalogue, wanted=2_000_000) == 0
""",
            str(folder.root),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert "Recording 1" in run.stdout
    assert _source_files(folder) == original


def test_preview_never_authorises_later_removal(tmp_path: Path) -> None:
    folder = _complete(tmp_path)
    original = _snapshot(folder.root)
    preview = subprocess.run(
        [sys.executable, "-m", "airsweeper.loss", str(folder.root)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "Recording 1" in preview.stdout
    assert _snapshot(folder.root) == original
    next((folder.root / "clips").rglob("*.zst")).unlink()
    before = _source_files(folder)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        assert _pressure(folder, catalogue) == 0
    assert _source_files(folder) == before

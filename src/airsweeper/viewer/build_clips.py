"""Build a viewer clip set for one prepared survey recording and an explicit sample range."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import zlib
from compression import zstd
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.survey_source import DB_LOW, DB_STEP, MAX_CUT, TILE, Archive, Waterfall

_SCHEMA = """
CREATE TABLE info(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE clip(key TEXT PRIMARY KEY, centre_hz INTEGER, flat_width_hz INTEGER,
    rate_hz INTEGER, samples INTEGER, source_first INTEGER, source_samples INTEGER,
    start_utc TEXT, scale REAL, bytes INTEGER, sha256 TEXT, partly_silent INTEGER);
CREATE TABLE clip_item(clip TEXT, protocol TEXT);
CREATE TABLE skipped(kind TEXT, protocol TEXT, frequency_hz INTEGER, reason TEXT, items INTEGER);
"""


def write_spectrum(folder: Path, water: Waterfall, gaps: tuple[tuple[int, int], ...]) -> None:
    """Write viewer tiles and their index, with gaps on the stored sample clock."""
    tiles, digests = [], []
    spectrum = folder / "spectrum"
    spectrum.mkdir()
    with (spectrum / "tiles.bin").open("wb") as body:
        for a in range(0, water.cells.shape[0], TILE):
            for b in range(0, water.cells.shape[1], TILE):
                part = water.cells[a : a + TILE, b : b + TILE]
                packed = zlib.compress(part.tobytes())
                tiles.append([0, "mean", a // TILE, b // TILE, body.tell(), len(packed), len(part)])
                digests.append(hashlib.sha256(packed).hexdigest()[:32])
                body.write(packed)
    index = {
        "version": 1,
        "rate_hz": water.rate,
        "centre_hz": water.centre,
        "tile": TILE,
        "db_low": DB_LOW,
        "db_step": DB_STEP,
        "window": "hann",
        "levels": [water.level()],
        "tiles": tiles,
        "tile_digests": digests,
        "gaps": [[at / water.rate, lost] for at, lost in gaps],
    }
    (spectrum / "index.json").write_text(json.dumps(index), encoding="utf-8")


def build(data: Path, name: str, recording: UUID, output: Path, first: int, samples: int) -> Path:
    """Publish a new sealed set, never replacing an earlier set or editing its source."""
    step = lambda: None
    archive = Archive.open(data, name, step)
    stop = first + samples
    if (
        not 0 <= first < stop <= archive.samples
        or not 0 < samples <= min(archive.rate, MAX_CUT)
        or not archive.continuous(first, stop)
    ):
        raise ValueError("cut must fit in one uninterrupted short stretch")
    signature = Waterfall.signature(data, name, step)
    water = Waterfall.open(data, name, step)
    if (
        Waterfall.signature(data, name, step) != signature
        or (water.centre, water.rate) != (archive.centre, archive.rate)
        or abs(water.seconds - archive.samples / archive.rate) > water.row_seconds
    ):
        raise ValueError("survey does not match recording")
    plan = hashlib.sha256(f"airsweeper.survey.clip:{recording.hex}".encode()).hexdigest()
    final = output / plan / "1" / "1"
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        raise FileExistsError("clip set already exists")
    with TemporaryDirectory(prefix=".building-", dir=final.parent) as scratch:
        folder = Path(scratch) / "set"
        clips = folder / "clips"
        clips.mkdir(parents=True)
        body = zstd.compress(b"".join(archive.blocks(first, stop, step)))
        digest = hashlib.sha256(body).hexdigest()
        key = hashlib.sha256(f"{plan}:{first}:{samples}:{digest}".encode()).hexdigest()
        (clips / f"{key}.sigmf-data.zst").write_bytes(body)
        start = archive.utc_at(first).isoformat()
        side = archive.side()
        side["global"]["airsweeper:scale"] = archive.scale
        side["captures"] = [
            {"core:sample_start": 0, "core:frequency": archive.centre, "core:datetime": start}
        ]
        (clips / f"{key}.sigmf-meta").write_text(json.dumps(side), encoding="utf-8")
        with closing(sqlite3.connect(folder / "clips.db")) as db:
            db.executescript(_SCHEMA)
            info = {
                "plan": plan,
                "ordinal": 1,
                "attempt": 1,
                # The worker takes the first half of a 64-digit source key. Other
                # spellings are hashed, so zero-fill the part not used by the viewer.
                "recording_uid": recording.hex.ljust(64, "0"),
                "source_start": archive.start.isoformat(),
                "source_rate_hz": archive.rate,
                "source_centre_hz": archive.centre,
                "source_samples": archive.samples,
            }
            db.executemany(
                "INSERT INTO info VALUES(?,?)", ((k, json.dumps(v)) for k, v in info.items())
            )
            db.execute(
                "INSERT INTO clip VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (
                    key,
                    archive.centre,
                    archive.width,
                    archive.rate,
                    samples,
                    first,
                    samples,
                    start,
                    archive.scale,
                    len(body),
                    digest,
                ),
            )
            db.commit()
        write_spectrum(folder, water, archive.gaps)
        listed = {}
        for path in folder.rglob("*"):
            if path.is_file():
                with path.open("rb") as fd:
                    listed[path.relative_to(folder).as_posix()] = hashlib.file_digest(
                        fd, "sha256"
                    ).hexdigest()
        (folder / "manifest.json").write_text(json.dumps({"files": listed}), encoding="utf-8")
        folder.rename(final)
    return final


def main(argv: list[str] | None = None) -> int:
    """Run the builder without printing local paths or recording details."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="survey data directory")
    parser.add_argument("name", help="recording basename without the SigMF suffix")
    parser.add_argument("recording", type=UUID, help="recording ID in the viewer")
    parser.add_argument("output", type=Path, help="clip set root directory")
    parser.add_argument("--first", type=int, required=True, help="first sample of the cut")
    parser.add_argument("--samples", type=int, required=True, help="number of samples to save")
    args = parser.parse_args(argv)
    try:
        build(args.data, args.name, args.recording, args.output, args.first, args.samples)
    except FileExistsError:
        parser.exit(1, "A clip set for this recording already exists. Choose a separate output.\n")
    except OSError, Problem, sqlite3.Error, ValueError:
        parser.exit(1, "Clip set could not be built. Check the archive, survey and sample range.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

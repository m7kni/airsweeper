"""Register survey visits within their snapshot, independently of the radio loader."""

import hashlib
import sqlite3
from uuid import UUID, uuid5

import psycopg
from psycopg.types.json import Jsonb

from airsweeper.packs import BandPlan
from airsweeper.sigmf import RecordingError, meta_path, read_meta
from airsweeper.storage import Folder, survey_path
from airsweeper.viewer import sweep_observations


def signal_key(snapshot: UUID, signal: int) -> UUID:
    """Identify a catalogue signal only within the snapshot that read it."""
    return uuid5(snapshot, str(signal))


def _present(folder: Folder, row: sqlite3.Row) -> bool:
    if row["state"] == "removed":
        return False
    root = folder.recordings
    path = meta_path(root, row["name"])
    if path.parent != root or path.is_symlink():
        return False
    try:
        meta = read_meta(path, allow_missing_data=True)
        data = root / meta.file
        return (
            not meta.removed
            and meta.centre_hz == row["centre_hz"]
            and meta.rate_hz == row["rate_hz"]
            and not data.is_symlink()
            and data.is_file()
        )
    except RecordingError, OSError, ValueError, TypeError, OverflowError:
        return False


def inventory(
    db: sqlite3.Connection, folder: Folder, visits: dict[int, sqlite3.Row], plan: BandPlan
) -> tuple[bytes, dict[int, bool]]:
    """Fingerprint the catalogue snapshot and saved spectra, never the samples.

    Include even unreported catalogue changes so a newer analysis can never be
    mistaken for a retry. Only the digest leaves this process.
    """
    digest = hashlib.sha256(b"observation-detail-and-groups-v1")
    digest.update(repr(plan).encode())
    present = {}
    for key, row in visits.items():
        present[key] = _present(folder, row)
        digest.update(repr((tuple(row), present[key])).encode())
        if row["done"]:
            path = survey_path(folder.root, row["name"])
            if path.resolve().parent != (folder.root / "spectra").resolve():
                raise ValueError("invalid spectrum path")
            try:
                with path.open("rb") as spectrum:
                    digest.update(hashlib.file_digest(spectrum, "sha256").digest())
            except FileNotFoundError:
                digest.update(b"absent")
    for table in ("analysis", "signal", "observation", "evidence", "unknown_group"):
        digest.update(table.encode())
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            digest.update(repr(tuple(row)).encode())
    return digest.digest(), present


def register(
    pg: psycopg.Connection,
    snapshot: UUID,
    visits: dict[int, sqlite3.Row],
    present: dict[int, bool],
) -> dict[int, int]:
    """Map catalogue recording IDs to the positions assigned to the plan rows."""
    positions = {key: pos for pos, key in enumerate(visits, 1)}
    with pg.cursor().copy("""COPY viewer_derived.sweep_source
        (sweep,position,state,samples_present,rate_hz) FROM STDIN""") as copy:
        for key, r in visits.items():
            copy.write_row((snapshot, positions[key], r["state"], present[key], r["rate_hz"]))
    return positions


def observations(
    pg: psycopg.Connection, db: sqlite3.Connection, snapshot: UUID, positions: dict[int, int]
) -> None:
    """Keep the source of every peak, not just the one representing each hearing."""
    with pg.cursor().copy("""COPY viewer_derived.sweep_observation
        (sweep,observation,recording,signal,hz,inside,detail) FROM STDIN""") as copy:
        for row, detail in sweep_observations.observations(db):
            sid = row["signal"]
            key = signal_key(snapshot, sid) if sid is not None else None
            copy.write_row(
                (
                    snapshot,
                    row["id"],
                    positions[row["recording"]],
                    key,
                    row["centre_hz"],
                    bool(row["inside"]),
                    Jsonb(detail),
                )
            )

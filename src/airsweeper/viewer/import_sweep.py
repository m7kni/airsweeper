"""Publish a read-only scan catalogue as one immutable viewer sweep."""

import argparse
import sqlite3
from bisect import bisect_left, bisect_right
from contextlib import closing
from itertools import combinations, groupby
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import BadZipFile

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from airsweeper import config, packs, taxonomy
from airsweeper.catalogue import SCHEMA, Catalogue
from airsweeper.model import NAMED_BY, Certainty
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import Survey
from airsweeper.viewer import survey_faults, survey_quiet, sweep_sources
from airsweeper.viewer.import_groups import import_groups
from airsweeper.viewer.settings import resolve
from airsweeper.viewer.sweep_sources import signal_key

_BINS = 128
_MAX_CELLS = 512
_LIMIT = 100_000


def _label(kind: str | None) -> str:
    known = taxonomy.load()
    if kind is None:
        return "Unidentified"
    return known[kind].label if kind in known else kind


_VISITS = """SELECT r.id,r.name,r.state,r.centre_hz,r.rate_hz,r.usable_hz,start_utc(r.start) AS at,
    r.seconds,r.gain,r.dropped,q.label,p.name AS stage,a.recording IS NOT NULL AS done,
    a.not_examined,a.floor_db,a.clip,
    r.state IN ('done','removed') AND r.error IS NULL AND a.not_examined=0
    AND a.errors='[]' AND coalesce(r.dropped,0)=0 AS complete
    FROM recording r JOIN radio q ON q.id=r.radio LEFT JOIN pass p ON p.id=r.pass
    LEFT JOIN analysis a ON a.recording=r.id ORDER BY r.centre_hz,at,r.id"""

# Several candidates in one recording can merge into the same signal. Keep the
# strongest for that visit, but use the catalogue's name across all visits.
_HITS = """WITH ranked AS (
    SELECT signal,recording,centre_hz,snr_db,duty,low_hz,high_hz,type,certainty,
        row_number() OVER (PARTITION BY signal,recording ORDER BY snr_db DESC,id) AS rank
    FROM observation o WHERE signal IS NOT NULL AND inside=0)
    SELECT * FROM ranked WHERE rank=1 ORDER BY signal,recording"""


# A decoder lock is not itself an integrity check. A weaker observation can
# carry the winning evidence even if another peak represents that visit.
_SIGNALS = """SELECT s.*,group_concat(DISTINCT o.basis) AS methods,
    max(o.basis='checksum' AND o.certainty=? AND EXISTS (
        SELECT 1 FROM evidence e WHERE e.observation=o.id AND e.type=s.type
        AND e.certainty=o.certainty AND e.error IS NULL)) AS passed
    FROM signal s LEFT JOIN observation o ON o.signal=s.id AND o.type=s.type AND o.inside=0
    GROUP BY s.id ORDER BY s.id"""


def _signals(
    pg: psycopg.Connection,
    db: sqlite3.Connection,
    snapshot: UUID,
    visits: dict[int, sqlite3.Row],
    plan: packs.BandPlan,
    positions: dict[int, int],
) -> None:
    starts = sorted(2 * r["centre_hz"] - r["usable_hz"] for r in visits.values() if r["done"])
    ends = sorted(2 * r["centre_hz"] + r["usable_hz"] for r in visits.values() if r["done"])
    groups = groupby(db.execute(_HITS), lambda o: o["signal"])
    with pg.cursor().copy("""COPY viewer_derived.sweep_signal
        (sweep,position,key,scan,hz,width_hz,type,band,confidence,method,checked,first_t,last_t,
         heard,covered,duty,levels,hidden) FROM STDIN""") as copy:
        rows = db.execute(_SIGNALS, (Certainty.DECODED,))
        for pos, (s, (sid, hits)) in enumerate(zip(rows, groups, strict=True), 1):
            if sid != s["id"]:
                raise ValueError("missing signal observations")
            hz = s["centre_hz"]
            band = plan.at(hz)
            covered = bisect_right(starts, 2 * hz) - bisect_left(ends, 2 * hz)
            levels: dict[str, float] = {}
            times = []
            methods = (s["methods"] or "").split(",")
            duty = 0.0
            complete = True
            for o in hits:
                r = visits[o["recording"]]
                if not r["done"] or 2 * abs(hz - r["centre_hz"]) > r["usable_hz"]:
                    complete = False  # e.g. a wide signal merged across slice edges
                times.append(r["at"])
                radio = r["label"]
                levels[radio] = max(levels.get(radio, o["snr_db"]), o["snr_db"])
                duty += o["duty"]
            copy.write_row(
                (
                    snapshot,
                    pos,
                    signal_key(snapshot, sid),
                    "main",
                    hz,
                    s["width_hz"],
                    _label(s["type"]),
                    band.name if band else None,
                    Certainty(s["certainty"]).name.lower(),
                    ", ".join(label for key, label in NAMED_BY.items() if key in methods) or None,
                    "passed" if s["passed"] else None,
                    min(times),
                    max(times),
                    len(times),
                    covered if complete else None,
                    duty / len(times),
                    Jsonb(levels),
                    s["type"] is None and s["best_snr_db"] < 10,
                )
            )
    with pg.cursor().copy("""COPY viewer_derived.sweep_hearing
        (sweep,signal,visit,at,radio,stage,seconds,hz,level_db,duty,width_hz,gain,snr_db,type,confidence,recording)
        FROM STDIN""") as copy:
        for sid, hits in groupby(db.execute(_HITS), lambda o: o["signal"]):
            key = signal_key(snapshot, sid)
            for visit, o in enumerate(hits, 1):
                r = visits[o["recording"]]
                copy.write_row(
                    (
                        snapshot,
                        key,
                        visit,
                        r["at"],
                        r["label"],
                        r["stage"],
                        r["seconds"],
                        o["centre_hz"],
                        o["snr_db"],
                        o["duty"],
                        o["high_hz"] - o["low_hz"],
                        r["gain"],
                        o["snr_db"],
                        _label(o["type"]),
                        Certainty(o["certainty"]).name.lower(),
                        positions[o["recording"]],
                    )
                )


def _spectrum(
    pg: psycopg.Connection,
    db: sqlite3.Connection,
    folder: Folder,
    snapshot: UUID,
    visits: dict[int, sqlite3.Row],
    low: int,
    cell: int,
    markers: list[int],
) -> None:
    trace = np.full(len(markers), np.nan)
    for centre, group in groupby(visits.values(), lambda r: r["centre_hz"]):
        latest = {}
        tunings: dict[tuple[str, int, int], survey_quiet.Coverage] = {}
        for r in group:
            key = (r["label"], r["rate_hz"], r["usable_hz"])
            coverage = tunings.setdefault(key, survey_quiet.Coverage())
            coverage.expected += 1
            if not r["done"]:
                continue
            path = survey_path(folder.root, r["name"])
            if path.resolve().parent != (folder.root / "spectra").resolve():
                raise ValueError("invalid spectrum path")
            try:
                survey = Survey.load(path, include_waterfall=False)
            except FileNotFoundError:
                continue  # missing spectra are not evidence of silence
            if survey.centre_hz != centre or survey.rate_hz != r["rate_hz"]:
                raise ValueError("spectrum does not match recording")
            keep = survey.usable
            hz = survey.freqs[keep]
            peak = (survey.max_db - survey.floor_db)[keep]
            mean = (survey.mean_db - survey.floor_db)[keep]
            if not np.isfinite(peak).all() or not np.isfinite(mean).all():
                raise ValueError("invalid spectrum levels")
            bins = np.floor((hz - low) * _BINS / cell).astype(int)
            valid = (bins >= 0) & (bins < len(trace))
            np.fmax.at(trace, bins[valid], peak[valid])
            latest[r["label"]] = hz, mean
            coverage.add(r, survey)
        survey_quiet.publish(pg, db, snapshot, centre, tunings)
        for a, b in combinations(sorted(latest), 2):
            fa, ma = latest[a]
            fb, mb = latest[b]
            _, ia, ib = np.intersect1d(fa, fb, assume_unique=True, return_indices=True)
            strong = np.maximum(ma[ia], mb[ib]) > 10
            if strong.sum() >= 2:
                diff = float(np.median((ma[ia] - mb[ib])[strong]))
                pg.execute(
                    """INSERT INTO viewer_derived.sweep_pair(sweep,centre_hz,a,b,difference_db,bins)
                    VALUES (%s,%s,%s,%s,%s,%s)""",
                    (snapshot, centre, a, b, diff, int(strong.sum())),
                )
    with pg.cursor().copy(
        "COPY viewer_derived.sweep_cell(sweep,cell,trace,markers) FROM STDIN"
    ) as copy:
        for i in range(0, len(trace), _BINS):
            values = [None if np.isnan(x) else float(x) for x in trace[i : i + _BINS]]
            copy.write_row((snapshot, i // _BINS, values, markers[i : i + _BINS]))


def import_sweep(pg: psycopg.Connection, folder: Folder) -> UUID:
    """Append one main scan atomically. The caller owns the viewer edit connection."""
    settings = config.load(folder.config)
    plan = packs.bandplan(settings.country, settings.bandplan_file(folder.root))
    snapshot = uuid4()
    with closing(Catalogue(folder.catalogue, readonly=True)) as source, pg.transaction():
        db = source.db
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
            raise ValueError("unsupported catalogue schema")
        visits = {r["id"]: r for r in db.execute(_VISITS + " LIMIT ?", (_LIMIT + 1,))}
        radios = sorted({r["label"] for r in visits.values()})
        if any(r["at"] is None or r["rate_hz"] <= 0 for r in visits.values()):
            raise ValueError("invalid recording time or sample rate")
        count = db.execute("SELECT count(*) FROM signal").fetchone()[0]
        if not 1 <= len(radios) <= 16 or len(visits) > _LIMIT or count > _LIMIT:
            raise ValueError("sweep needs 1 to 16 radios and at most 100000 recordings and signals")
        low = max(0, min(r["centre_hz"] - r["usable_hz"] // 2 for r in visits.values()))
        high = max(r["centre_hz"] + r["usable_hz"] // 2 for r in visits.values())
        first, last = db.execute("SELECT min(centre_hz),max(centre_hz) FROM signal").fetchone()
        if count:
            low, high = min(low, first), max(high, last)
        span = high - low + 1
        cell = max(4_000_000, (span + _MAX_CELLS - 1) // _MAX_CELLS)
        markers = [0] * (((span + cell - 1) // cell) * _BINS)
        for (hz,) in db.execute("SELECT centre_hz FROM signal"):
            markers[(hz - low) * _BINS // cell] += 1
        digest, present = sweep_sources.inventory(db, folder, visits, plan)
        saved = pg.execute(
            """INSERT INTO viewer_derived.sweep(id,low_hz,cell_hz,radios,main_visits,main,source_digest)
            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (source_digest)
            DO UPDATE SET republished=clock_timestamp() RETURNING id""",
            (snapshot, low, cell, radios, sum(r["done"] for r in visits.values()), count, digest),
        )
        published = saved.fetchone()
        if not published:
            raise ValueError("sweep not published")
        if published[0] != snapshot:
            return published[0]
        with pg.cursor().copy("""COPY viewer_derived.sweep_plan
            (sweep,position,centre_hz,radio,stage,start_t,seconds,lost,done,not_examined,
            usable_hz,gain,floor_db,clip) FROM STDIN""") as copy:
            for pos, r in enumerate(visits.values(), 1):
                lost = None if r["dropped"] is None else r["dropped"] / r["rate_hz"]
                copy.write_row(
                    (
                        snapshot,
                        pos,
                        r["centre_hz"],
                        r["label"],
                        r["stage"],
                        r["at"],
                        r["seconds"],
                        lost,
                        r["done"],
                        r["not_examined"],
                        r["usable_hz"],
                        r["gain"],
                        r["floor_db"],
                        r["clip"],
                    )
                )
        survey_faults.publish(pg, db, snapshot, visits)
        positions = sweep_sources.register(pg, snapshot, visits, present)
        _signals(pg, db, snapshot, visits, plan, positions)
        sweep_sources.observations(pg, db, snapshot, positions)
        import_groups(pg, db, snapshot, signal_key)
        _spectrum(pg, db, folder, snapshot, visits, low, cell, markers)
    return snapshot


def main(argv: list[str] | None = None) -> int:
    """Print the published snapshot ID, never the connection string or source values."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="survey folder containing catalogue.db")
    parser.add_argument("--config", type=Path, required=True, help="viewer configuration")
    args = parser.parse_args(argv)
    try:
        settings = resolve(config.load(args.config).viewer, args.config.parent)
        if not settings.edit_dsn:
            raise config.ConfigError("sweep import needs edit_dsn_file")
        with psycopg.connect(settings.edit_dsn, connect_timeout=5) as pg:
            snapshot = import_sweep(pg, Folder(args.data))
    except (
        psycopg.Error,
        sqlite3.Error,
        OSError,
        ValueError,
        KeyError,
        BadZipFile,
        EOFError,
    ) as error:
        parser.exit(
            1,
            f"Sweep import failed ({type(error).__name__}). Check the catalogue, spectra and migrated viewer database.\n",
        )
    print(snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

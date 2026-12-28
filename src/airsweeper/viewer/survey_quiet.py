"""Measure the unoccupied part of each tuning while the importer reads its spectra."""

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from math import isfinite
from uuid import UUID

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from airsweeper.quiet import BURST_S, Average, Slice, measure
from airsweeper.survey import Survey


@dataclass
class Coverage:
    """One radio, centre, rate and usable width. Missing visits never add silence."""

    expected: int = 0
    ids: list[int] = field(default_factory=list)
    average: Average | None = None

    def add(self, visit: sqlite3.Row, survey: Survey) -> None:
        """Count only comparable spectra from completed, error-free analyses."""
        if (
            not visit["complete"]
            or survey.usable_hz != visit["usable_hz"]
            or not isfinite(survey.seconds)
            or survey.seconds < BURST_S
            or not np.isfinite(survey.mean_db - survey.floor_db).all()
        ):
            return
        # A flat trace (for example, all zero samples) cannot establish a noise floor.
        usable = survey.mean_db[survey.usable]
        if not usable.size or np.ptp(usable) == 0:
            return
        if self.average is None:
            self.average = Average(survey)
        elif np.array_equal(self.average.shape.freqs, survey.freqs):
            self.average.add(survey)
        else:
            return
        self.ids.append(visit["id"])

    def report(self, db: sqlite3.Connection, radio: str, low: int, high: int) -> dict:
        """Keep the old page's limits and lines, even for an incomplete average."""
        result = {
            "answer": "not enough data",
            "recordings": len(self.ids),
            "expected": self.expected,
            "faint": [],
            "verdict": None,
            "carrier_db": None,
            "steady_db": None,
            "burst_db": None,
        }
        if self.average is None:
            return result
        seen = db.execute(
            "SELECT signal,low_hz,high_hz FROM observation WHERE inside=0 "
            "AND recording IN (SELECT value FROM json_each(?))",
            (json.dumps(self.ids),),
        ).fetchall()
        lines, carrier, steady = measure(self.average, [(a, b) for _, a, b in seen])
        burst = self.average.burst_db
        one = Slice(
            radio,
            low,
            high,
            len(self.ids),
            self.average.seconds,
            len({s for s, _, _ in seen}),
            lines,
            carrier,
            steady,
            burst,
        )
        result.update(verdict=one.verdict(), faint=[asdict(line) for line in lines])
        for key, value in (("carrier_db", carrier), ("steady_db", steady), ("burst_db", burst)):
            if isfinite(value):
                result[key] = value
        # A detected signal is not a quiet slice. Keep its measured limits but
        # don't recast a known signal as a faint one either.
        if len(self.ids) == self.expected >= 2 and all(map(isfinite, (carrier, steady, burst))):
            if lines:
                result["answer"] = "faint signal"
            elif not seen:
                result["answer"] = "quiet"
        return result


def publish(
    pg: psycopg.Connection,
    db: sqlite3.Connection,
    snapshot: UUID,
    centre: int,
    tunings: dict[tuple[str, int, int], Coverage],
) -> None:
    """Save one report per tuning, including tunings with no usable spectrum."""
    for (radio, rate, width), coverage in tunings.items():
        low, high = centre - width // 2, centre + width // 2
        pg.execute(
            """INSERT INTO viewer_derived.sweep_quiet
            (sweep,centre_hz,radio,rate_hz,usable_hz,report) VALUES (%s,%s,%s,%s,%s,%s)""",
            (snapshot, centre, radio, rate, width, Jsonb(coverage.report(db, radio, low, high))),
        )

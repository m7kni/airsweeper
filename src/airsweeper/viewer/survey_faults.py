"""Publish only registry labels, counts and fixed fault classes from the survey."""

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from uuid import UUID

import psycopg

from airsweeper import __version__
from airsweeper.analyse import SHORTEST_LIMIT_S
from airsweeper.channel import WIDEST_HZ
from airsweeper.detectors import detectors
from airsweeper.model import Candidate, Span

# Allow for setup before the examiner starts its timer against SHORTEST_LIMIT_S.
_SETUP_ALLOWANCE_S = 5.0


def _fault(reason: str) -> str:
    # ToolError includes the executable. Neither it nor exception names are safe labels.
    tail = reason.rsplit(": ", 1)[-1]
    if tail in {"TimeoutError", "TimeoutExpired", "timeout"}:
        return "timeout"
    if tail == "missing":
        return "missing tool"
    if tail == "crash" or tail.startswith("exit "):
        return "tool failure"
    return "other"


def _recovered(
    db: sqlite3.Connection, recording: int, recovers: Callable[[float, int, int, int], bool]
) -> bool:
    """Whether slice recovery is known to have run: eligible, whole and before the deadline."""
    row = db.execute(
        """SELECT r.centre_hz,r.rate_hz,r.usable_hz,r.seconds,r.dropped,a.took_s
        FROM recording r JOIN analysis a ON a.recording=r.id WHERE r.id=?""",
        (recording,),
    ).fetchone()
    if row is None:
        return False
    # Gapped recordings only search their longest section, which may be skipped,
    # and a run near the time limit may have been cut short.
    if row["dropped"] not in (None, 0) or row["took_s"] >= SHORTEST_LIMIT_S - _SETUP_ALLOWANCE_S:
        return False
    return recovers(row["seconds"], row["centre_hz"], row["usable_hz"], row["rate_hz"])


def _asked(db: sqlite3.Connection, recording: int) -> set[str]:
    """Infer zero-finding runs only for this analyser version's built-in detectors."""
    # The catalogue has no per-invocation log. Replay the examiner's eligibility
    # checks, never the detectors or the importing host's program availability.
    builtins = [d for d in detectors() if not d.needs]
    asked = {d.name for d in builtins if d.scope == "slice"}
    channels = [d for d in builtins if d.scope == "channel"]
    recovery = next((d for d in builtins if d.name == "inmarsat-c"), None)
    recovers = getattr(recovery, "recovers", None)
    if recovery is not None and callable(recovers) and _recovered(db, recording, recovers):
        asked.add(recovery.name)
    for row in db.execute(
        """SELECT id,low_hz,high_hz,centre_hz,snr_db,peak_db,duty,spans,found
        FROM observation WHERE recording=? AND examined=1 AND teeth IS NULL
        AND high_hz-low_hz<=?""",
        (recording, WIDEST_HZ),
    ):
        candidate = Candidate(
            id=row["id"],
            low_hz=row["low_hz"],
            high_hz=row["high_hz"],
            centre_hz=row["centre_hz"],
            snr_db=row["snr_db"],
            peak_db=row["peak_db"],
            duty=row["duty"],
            spans=tuple(Span(*span) for span in json.loads(row["spans"])),
            origin=row["found"],
        )
        asked.update(d.name for d in channels if d.name not in asked and d.wants(candidate))
    return asked


def publish(
    pg: psycopg.Connection, db: sqlite3.Connection, snapshot: UUID, visits: dict[int, sqlite3.Row]
) -> None:
    """Keep the plan's numbering, including recordings with no analysis or signals."""
    registry = detectors()
    with pg.cursor().copy("""COPY viewer_derived.sweep_outcome
        (sweep,position,detector,stage,state,count,fault) FROM STDIN""") as copy:
        for position, recording in enumerate(visits, 1):
            analysis = db.execute(
                "SELECT turned_off,errors,code_version FROM analysis WHERE recording=?",
                (recording,),
            ).fetchone()
            disabled: set[str] = set()
            hits: Counter[str] = Counter()
            faults: defaultdict[str, Counter[str]] = defaultdict(Counter)
            if analysis:
                disabled.update(json.loads(analysis["turned_off"]))
                for name, reason, n in db.execute(
                    """SELECT e.detector,e.error,count(*) FROM observation o
                    JOIN evidence e ON e.observation=o.id WHERE o.recording=?
                    GROUP BY e.detector,e.error""",
                    (recording,),
                ):
                    if reason is None:
                        hits[name] += n
                    else:
                        faults[name][reason] += n
                # The summary repeats candidate faults once each, but is the
                # only record of a slice failure without a candidate.
                for message in json.loads(analysis["errors"]):
                    name, _, reason = message.partition(": ")
                    faults[name].setdefault(reason, 1)
            asked = (
                _asked(db, recording)
                if analysis and analysis["code_version"] == __version__
                else set()
            )
            for detector in registry:
                name, stage = detector.name, detector.scope
                fault = None
                count = 0
                if failures := faults.get(name):
                    labels = {_fault(reason) for reason in failures}
                    fault = labels.pop() if len(labels) == 1 else "multiple"
                    state, count = "failed", failures.total()
                elif name in disabled:
                    state = "disabled"
                elif hits[name] or name in asked:
                    state, count = "ran", hits[name]
                else:
                    state = "not examined"
                copy.write_row((snapshot, position, name, stage, state, count, fault))

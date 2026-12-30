"""Preserve each observation's evidence, never its content, error text or raw facts."""

import json
import math
import sqlite3
from collections.abc import Iterator
from itertools import groupby
from typing import Any

from airsweeper import taxonomy
from airsweeper.detectors.artefact import CLIPPED
from airsweeper.model import Certainty, Evidence
from airsweeper.naming import disputed_rivals
from airsweeper.receiver import Suspect

_FIELDS = (
    "occupied_hz",
    "burst_s",
    "repeat_s",
    "envelope_cv",
    "carrier_fraction",
    "deviation_hz",
    "levels",
    "line_hz",
    "line_db",
)
_SHAPES = {"carrier", "sidebands", "constant_envelope", "on_off", "noise_like"}


def _measurements(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    values = json.loads(raw)
    kept: dict[str, Any] = {}
    for name in _FIELDS:
        value = values.get(name)
        kept[name] = value if isinstance(value, int | float) and math.isfinite(value) else None
    kept["waveform"] = sorted(_SHAPES.intersection(values.get("waveform", [])))
    return kept


def observations(db: sqlite3.Connection) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
    """Stream each peak with just its own findings, including ungrouped peaks."""
    known = taxonomy.load()

    def label(kind: str | None) -> str | None:
        return known[kind].label if kind is not None and kind in known else kind

    rows = db.execute(
        """SELECT o.id,o.recording,o.signal,o.type,o.certainty,o.disputed,o.hint,
        o.examined,o.capped,o.measurements,o.teeth IS NULL AS individual,o.centre_hz,o.snr_db,
        o.bursts,o.duty,o.inside,s.suspect,s.disputed AS signal_disputed,
        a.clip > ? AND o.type IS NOT 'overload' AS possible_overload,
        e.detector,e.type AS kind,e.certainty AS level,e.score,
        e.error IS NOT NULL AS failed,json_type(e.facts,'$.teeth') IS NOT NULL AS comb
        FROM observation o LEFT JOIN signal s ON s.id=o.signal
        LEFT JOIN analysis a ON a.recording=o.recording
        LEFT JOIN evidence e ON e.observation=o.id ORDER BY o.id,e.id""",
        (CLIPPED,),
    )
    for _, group in groupby(rows, lambda row: row["id"]):
        evidence = []
        findings = []
        for row in group:
            if not row["detector"]:
                continue
            kind, level = row["kind"], row["level"]
            findings.append(
                {
                    "detector": row["detector"],
                    "type": label(kind),
                    "certainty": Certainty(level).name.lower() if level else None,
                    "score": row["score"],
                    "failed": bool(row["failed"]),
                }
            )
            if not row["failed"] and kind and kind in known and level is not None:
                facts = {"teeth": True} if row["comb"] else {}
                evidence.append(Evidence(kind, Certainty(level), row["score"], facts))
        # Only the evidence for this one observation may supply its rival names.
        rivals = (
            disputed_rivals(
                evidence,
                known,
                individual=bool(row["individual"]),
                shown=(row["type"], row["certainty"]),
            )
            if row["disputed"]
            else {}
        )
        detail = {
            "type": label(row["type"]),
            "certainty": Certainty(row["certainty"]).name.lower(),
            "capped": bool(row["capped"]),
            "disputed": bool(row["disputed"]),
            "signal_disputed": bool(row["signal_disputed"]),
            "hint": known[row["hint"]].label if row["hint"] in known else None,
            "possible_overload": bool(row["possible_overload"]),
            "examined": bool(row["examined"]),
            "doubt": Suspect(**json.loads(row["suspect"])).reason() if row["suspect"] else None,
            "hz": row["centre_hz"],
            "snr_db": round(row["snr_db"], 1),
            "bursts": row["bursts"],
            "duty": round(row["duty"], 3),
            "measurements": _measurements(row["measurements"]),
            "rivals": [label(kind) for kind in rivals],
            "findings": findings,
        }
        yield row, detail

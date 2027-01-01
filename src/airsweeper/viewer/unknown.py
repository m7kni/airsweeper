"""Unknown signal families. The owner's edits follow the item, not a loader's group number."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, LiteralString
from uuid import UUID

from airsweeper.viewer import content
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title

STEP = "unknown"
FEATURES = (
    "freq_hz",
    "bandwidth_hz",
    "seconds",
    "snr_db",
    "modulation",
    "symbol_rate",
    "deviation_hz",
    "repeat_seconds",
    "occupied_hz",
    "line_hz",
)


def group(value: Any) -> str:
    """Normalise public family identifiers both for links and for edits."""
    try:
        return str(UUID(str(value)))
    except ValueError as exc:
        raise Problem("bad_group", "Choose a signal group.") from exc


store.KINDS["group_name"] = store.Kind(False, True, group, store.KINDS["note"].value)
store.KINDS["signal_group"] = store.Kind(True, True, store.KINDS["note"].subject, group)

# These name no item: the place of the line fits a clock, or its breaks fit those of other lines.
LINES = {
    "steady": "Steady line, no data",
    "receiver": "Steady line of the receiver",
    "together": "Broken line, no data",
}

# On an overview page, look up only the edits for the bounded slice. Inside a family,
# visit the natural family and the owner's moves into it separately, not every signal.
CHOICE = """(SELECT (d.value#>>'{}')::uuid FROM viewer.item i JOIN viewer.edit d ON d.item=i.id
    WHERE i.recording=u.recording AND i.key=u.key AND d.kind='signal_group')"""
MEMBERS = f"""SELECT u.* FROM viewer_derived.unknown_signal u
    WHERE u.family=%(group)s AND {CHOICE} IS NULL
    UNION ALL SELECT u.* FROM viewer.edit d JOIN viewer.item i ON i.id=d.item
    JOIN viewer_derived.unknown_signal u ON u.recording=i.recording AND u.key=i.key
    WHERE d.kind='signal_group' AND d.value=to_jsonb(%(group)s::text) AND u.family IS NOT NULL"""


def members(explained: bool) -> LiteralString:
    """Use the same membership for review, reference selection and bulk edits."""
    return MEMBERS if explained else f"SELECT * FROM ({MEMBERS}) m WHERE checked_reason IS NULL"


def bounds(text: str) -> tuple[float, float]:
    """Inclusive limits shared by the grouped and chronological lists."""
    try:
        first, sep, last = text.partition("..")
        low, high = float(first), float(last if sep else first)
        if not (math.isfinite(low) and math.isfinite(high) and low <= high):
            raise ValueError
    except (ValueError, OverflowError) as exc:
        raise Problem("bad_range", "Use a number or an increasing range such as 10..30.") from exc
    return low, high


def filters(params: Mapping[str, str], args: dict) -> str:
    """Filter measured columns before ranking or paging. SQL nulls never match."""
    tests = []
    for name in FEATURES:
        if not (text := params.get(name)):
            continue
        if name == "modulation":
            args[name] = text
            tests.append("lower(modulation)=lower(%(modulation)s)")
        else:
            if name in ("occupied_hz", "line_hz"):
                first, sep, last = text.partition("..")
                if sep and bool(first.strip()) != bool(last.strip()):
                    args[name], _ = bounds(first.strip() or last.strip())
                    op = ">=" if first.strip() else "<="
                    tests.append(f"{name} {op} %({name})s")
                    continue
            args[name], args[name + "_max"] = bounds(text)
            tests.append(f"{name} BETWEEN %({name})s AND %({name}_max)s")
    return " AND ".join(tests) or "true"


def measurements(row: dict, reference: dict | None) -> dict[str, Any]:
    """Only measured columns allowed even on protected items. No decoder fields or bodies."""
    values = {
        name: row[name] for name in FEATURES if content.shows((name,), row[name], content.COLUMNS)
    }
    if reference is not None:
        difference = {}
        for name, value in values.items():
            other = reference[name]
            if value is not None and other is not None:
                difference[name] = value == other if name == "modulation" else value - other
        values["difference"] = difference
    if reason := row.get("checked_reason"):
        protocol = row["checked_protocol"]
        values["overlap"] = {
            "key": row["checked_key"],
            "recording": (row["checked_recording"] or row["recording"]).hex
            if row["checked_key"]
            else None,
            "protocol": protocol,
            "title": LINES.get(reason) or title(protocol),
            "reason": reason,
            "offset_hz": row["checked_offset_hz"],
            "clock": row["checked_clock"],
        }
    return values

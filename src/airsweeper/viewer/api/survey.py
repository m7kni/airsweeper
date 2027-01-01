"""Local detector capabilities, UK reference data and publication progress."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper import detectors, reference, taxonomy
from airsweeper.viewer.api.recordings import _jobs, _may_read
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp

_ATTRIBUTION = (
    "Contains information from the Ofcom Wireless Telegraphy Register, © Ofcom, "
    "licensed under the Open Government Licence v3.0."
)
# Decoder and channel protocol names that stand for a signal type in the register lookup.
_MODES = {
    "nfm": "nfm-voice",
    "business-fm": "nfm-voice",
    "marine-fm": "nfm-voice",
    "repeater-fm": "nfm-voice",
    "short-fm": "nfm-voice",
    "amateur-fm": "nfm-voice",
    "am": "am-voice",
    "airband-am": "am-voice",
    "nxdn48": "nxdn",
    "nxdn96": "nxdn",
    "p25": "p25-1",
    "p25p2": "p25-2",
    "tetra": "tetra-down",
    "mpt": "mpt1327",
}


def _kind(kind: str | None) -> str | None:
    """A taxonomy type for a known name, else no type so the lookup stays by frequency."""
    if not kind:
        return None
    known = taxonomy.load()
    mode = kind.strip().lower()
    if mode in known:
        return mode
    mapped = _MODES.get(mode)
    return mapped if mapped in known else None


def _capabilities() -> JSONResponse:
    known = taxonomy.load()
    by_type = detectors.detectors_by_type()
    missing = {d.name: detectors.missing_programs(d) for d in detectors.detectors()}
    rows = []
    for key, kind in known.items():
        names = by_type.get(key, [])
        rows.append(
            {
                "id": key,
                "label": kind.label,
                "family": kind.family,
                "recognition": kind.recognition,
                "reason": kind.reason,
                "detectors": names,
                "available": any(not missing[name] for name in names),
                "missing": sorted({p for name in names for p in missing[name]}),
                **asdict(known.quality.get(key, taxonomy.Quality())),
            }
        )
    return JSONResponse({"types": rows})


async def capabilities(request: Request) -> JSONResponse:
    """Recognition, programs available on the viewer host and benchmark marks by type."""
    return await asyncio.to_thread(_capabilities)


def _lookup(hz: int, kind: str | None) -> JSONResponse:
    # Only the reduced public UK pack. Never fetch, consult the receiver location or
    # expose the underlying register rows. A licence is not evidence of reception.
    register = reference.register("uk")
    found = register.possible_users(hz, _kind(kind)) if register else []
    return JSONResponse(
        {
            "dated": register.dated if register else None,
            "possible_users": [asdict(row) for row in found],
            "attribution": _ATTRIBUTION if found else None,
        }
    )


async def register(request: Request) -> JSONResponse:
    """Suggest possible users from the local Ofcom register, not signal identifications."""
    values = request.query_params
    if set(values) - {"hz", "type"} or len(values.multi_items()) != len(values):
        raise Problem("bad_filter", "Give one frequency and optionally one signal type.")
    text = values.get("hz", "")
    if not (
        text.isascii() and text.isdigit() and len(text) <= 10 and 0 < int(text) <= 6_000_000_000
    ):
        raise Problem("bad_frequency", "Give a whole frequency in Hz up to 6 GHz.")
    return await asyncio.to_thread(_lookup, int(text), values.get("type"))


async def harvest(request: Request) -> JSONResponse:
    """Count accepted results published or waiting for import, excluding unfinished jobs."""
    async with request.app.state.db.read() as conn:
        jobs = await _jobs(conn)
        if not jobs or not await _may_read(conn, "radio.harvest_job"):
            return JSONResponse({"published": None, "waiting": None})
        result = await conn.execute(f"""SELECT count(*) FILTER (WHERE state='done'),
            count(*) FILTER (WHERE state IN ('waiting','import_failed')) FROM {jobs} AS accepted""")
        [(published, waiting)] = await result.fetchall()
    return JSONResponse({"published": published, "waiting": waiting})


async def harvest_status(request: Request) -> JSONResponse:
    """Read the last load, accepted recordings and hours in the shared harvest search copy."""
    headers = {"cache-control": "private, no-store"}
    async with request.app.state.db.read() as conn:
        jobs = await _jobs(conn, latest_load=True)
        if not jobs or not await _may_read(conn, "radio.harvest_job"):
            return JSONResponse({"status": None}, headers=headers)
        # A failed top-up leaves the previous load in place. An explicitly rejected
        # job loses its loaded mark, even if an earlier attempt had a last load.
        result = await conn.execute(f"""SELECT max(last_loaded) FILTER (WHERE loaded IS NOT NULL), count(loaded),
            count(*) FILTER (WHERE loaded IS NULL),
            coalesce(sum(seconds) FILTER (WHERE loaded IS NOT NULL), 0)/3600.0
            FROM {jobs} AS accepted WHERE state IN ('done','waiting','import_failed')""")
        [(last, loaded, waiting, hours)] = await result.fetchall()
    return JSONResponse(
        {
            "status": {
                "last_loaded": stamp(last) if last else None,
                "loaded": loaded,
                "waiting": waiting,
                "hours": hours,
            }
        },
        headers=headers,
    )


routes = [
    Route("/detectors", capabilities),
    Route("/register", register),
    Route("/harvest", harvest),
    Route("/harvest/status", harvest_status),
]

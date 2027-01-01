"""Saved recording links, including visits with no observations."""

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.api.summary import _open, _rows
from airsweeper.viewer.api.sweep import _order, _page, _params
from airsweeper.viewer.errors import Problem

_SOURCES = """SELECT position AS recording,centre_hz,radio,stage,start_t,seconds,
    rate_hz,usable_hz,state,samples_present,
    (SELECT count(*) FROM viewer_derived.sweep_observation o
        WHERE o.sweep=s.sweep AND o.recording=s.position AND NOT inside) AS observations
    FROM viewer_derived.sweep_source s JOIN viewer_derived.sweep_plan USING(sweep,position)
    WHERE sweep=%(id)s"""


async def sources(request: Request) -> JSONResponse:
    """List registered survey recordings in plan order by default. Presence was checked at import."""
    # Older callers page by plan position. Opt-in sorting pages by row instead.
    sql = _SOURCES + " AND position>%(offset)s ORDER BY position LIMIT %(limit)s"
    if "sort" in request.query_params:
        order = _order(
            request,
            {
                "recording": "position",
                "state": "state",
                "samples": "samples_present",
                "found": "observations",
                "radio": "radio",
                "start": "start_t",
                "centre": "centre_hz",
                "seconds": "seconds",
                "stage": "stage",
            },
            "recording",
            "position",
        )
        sql = f"{_SOURCES} ORDER BY {order} LIMIT %(limit)s OFFSET %(offset)s"
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(conn, sql, values)
    return _page("sources", rows, values)


async def source(request: Request) -> JSONResponse:
    """Read one recording and its observations, including weaker and ungrouped peaks."""
    position = request.path_params["position"]
    if not 1 <= position <= 100_000:
        raise Problem("gone", "No such recording in this sweep.", 404)
    cursor = request.query_params.get("peak", "0")
    if not (cursor.isascii() and cursor.isdigit() and len(cursor) <= 19 and int(cursor) < 2**63):
        raise Problem("bad_peak", "Use the next observation link from this recording.")
    async with _open(request) as conn:
        values = await _params(request, conn)
        values.update(position=position, peak=int(cursor))
        rows = await _rows(conn, _SOURCES + " AND position=%(position)s", values)
        if not rows:
            raise Problem("gone", "No such recording in this sweep.", 404)
        peaks = await _rows(
            conn,
            """SELECT observation::text AS peak,signal::text,hz,inside
            FROM viewer_derived.sweep_observation WHERE sweep=%(id)s AND recording=%(position)s
            AND observation>%(peak)s ORDER BY observation LIMIT 51""",
            values,
        )
    return JSONResponse(
        {
            "source": rows[0],
            "peaks": peaks[:50],
            "next": peaks[49]["peak"] if len(peaks) > 50 else None,
        }
    )


routes = [
    Route("/sweep/{snapshot:uuid}/sources", sources),
    Route("/sweep/{snapshot:uuid}/sources/{position:int}", source),
]

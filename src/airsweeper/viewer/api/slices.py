"""Group recorded visits without counting a visit once per detector."""

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.api.summary import _open, _rows
from airsweeper.viewer.api.sweep import _order, _page, _params
from airsweeper.viewer.errors import Problem


async def slices(request: Request) -> JSONResponse:
    """Survey slices by centre frequency, receiver and usable width, 50 at a time."""
    order = _order(
        request,
        {
            "centre": "centre_hz",
            "radio": "radio",
            "width": "usable_hz",
            "visits": "visits",
            "seconds": "seconds",
            "floor": "floor_db",
            "gain": "gain",
            "clip": "clip",
            "not-examined": "not_examined",
        },
        "centre",
        "centre_hz,radio,usable_hz",
    )
    async with _open(request) as conn:
        values = await _params(request, conn)
        receiver = request.query_params.get("receiver")
        if receiver:
            found = await conn.execute(
                "SELECT 1 FROM viewer_derived.sweep WHERE id=%s AND %s=ANY(radios)",
                (values["id"], receiver),
            )
            if not await found.fetchone():
                raise Problem("bad_filter", "Choose a receiver from this sweep.")
        values["receiver"] = receiver or None
        # Keep totals even for an offset beyond the last page. Only read detector
        # rows for the displayed tunings, after aggregating the visit measurements.
        rows = await _rows(
            conn,
            f"""WITH grouped AS MATERIALIZED (
                SELECT centre_hz, radio, usable_hz, count(*) AS visits,
                    CASE WHEN count(seconds)=count(*) THEN sum(seconds::float8) END AS seconds,
                    avg(floor_db) AS floor_db, avg(gain) AS gain, max(clip) AS clip,
                    CASE WHEN count(not_examined)=count(*) THEN sum(not_examined) END AS not_examined,
                    array_agg(position) AS positions
                FROM viewer_derived.sweep_plan
                WHERE sweep=%(id)s AND (%(receiver)s::text IS NULL OR radio=%(receiver)s)
                GROUP BY centre_hz, radio, usable_hz
            ), page AS (
                SELECT * FROM grouped ORDER BY {order}
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT count(*) AS total, coalesce(sum(visits),0)::int AS visits,
                (SELECT jsonb_agg(to_jsonb(p) - 'positions' || jsonb_build_object('turned_off',
                    CASE WHEN p.not_examined IS NOT NULL THEN ARRAY(
                        SELECT DISTINCT detector FROM viewer_derived.sweep_outcome
                        WHERE sweep=%(id)s AND position=ANY(p.positions) AND state='disabled'
                        ORDER BY detector) END) ORDER BY {order})
                FROM page p) AS slices
            FROM grouped""",
            values,
        )
    summary = rows[0]
    return _page("slices", summary.pop("slices") or [], values, **summary)


routes = [Route("/sweep/{snapshot:uuid}/slices", slices)]

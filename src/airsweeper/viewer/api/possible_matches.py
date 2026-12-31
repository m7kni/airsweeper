"""Compare recording bounds with independent calls, without reading content or audio."""

from datetime import datetime
from uuid import UUID

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import paging
from airsweeper.viewer.api.recordings import _only, _span
from airsweeper.viewer.api.summary import _hertz, _open, _rows
from airsweeper.viewer.errors import Problem


async def possible_matches(request: Request) -> JSONResponse:
    """Calls overlapping the interval, with centres inside the inclusive frequency range."""
    _only(request, "from", "to", "low", "high", "after", "links")
    start, end = _span(request)
    low, high = _hertz(request, "low"), _hertz(request, "high")
    if low is None or high is None or low > high:
        raise Problem("bad_number", "Choose a lower and upper frequency in hertz, in order.")
    after = request.query_params.get("after")
    links = request.query_params.get("links")
    if links not in (None, "1"):
        raise Problem("bad_filter", "Set links to 1 to include call links.")
    # A call of unknown length is evidence only at its start. Do not assume a maximum
    # duration: an earlier call can cover the whole visit. Neither touching edge counts.
    async with _open(request) as conn:
        if after:
            edge = paging._open(after)
        else:
            top = await (await conn.execute("SELECT coalesce(max(id),0) FROM event")).fetchone()
            assert top
            # Every candidate starts strictly before end, including on a return to page one.
            edge = paging._Place(top[0], end)
        rows = await _rows(
            conn,
            """SELECT e.id,e.t,e.freq_hz,e.seconds,p.name AS type,
                CASE WHEN %(links)s THEN e.event_key END AS key,
                CASE WHEN %(links)s THEN (
                    SELECT r.uid FROM radio.recording r WHERE r.id=e.recording_id
                ) END AS recording
            FROM radio.event e LEFT JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE e.kind='call' AND e.freq_hz BETWEEN %(low)s AND %(high)s
                AND e.t<%(end)s AND (e.t>=%(start)s OR
                    e.t+e.seconds*interval '1 second'>%(start)s)
                AND e.id<=%(marker)s
                AND (e.t,e.freq_hz,e.id)<(%(time)s,%(hz)s,%(id)s)
            ORDER BY e.t DESC,e.freq_hz DESC,e.id DESC LIMIT 51""",
            {
                "low": low,
                "high": high,
                "start": start,
                "end": end,
                "marker": edge.marker,
                "links": links == "1",
                "time": edge.t,
                "hz": edge.uid.int,
                "id": edge.recording.int,
            },
        )
    following = None
    if len(rows) > 50:
        rows.pop()
        last = rows[-1]
        # The two fixed-width slots hold the tie breakers for this ordering.
        following = paging._seal(
            paging._Place(
                edge.marker,
                datetime.fromisoformat(last["t"]),
                UUID(int=last["freq_hz"]),
                UUID(int=last["id"]),
            )
        )
    for row in rows:
        del row["id"]
        key, recording = row.pop("key"), row.pop("recording")
        if key and recording is not None:
            row["item"] = {"key": key, "recording": recording.hex}
    return JSONResponse({"calls": rows, "start": paging._seal(edge), "after": following})


routes = [Route("/sweep/possible-calls", possible_matches)]

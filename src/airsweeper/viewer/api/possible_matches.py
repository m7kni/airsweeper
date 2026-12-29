"""Compare recording bounds with independent calls, without reading content or audio."""

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.api.recordings import _number, _only, _span
from airsweeper.viewer.api.summary import _hertz, _open, _rows
from airsweeper.viewer.errors import Problem


async def possible_matches(request: Request) -> JSONResponse:
    """Calls overlapping the interval, with centres inside the inclusive frequency range."""
    _only(request, "from", "to", "low", "high", "after")
    start, end = _span(request)
    low, high = _hertz(request, "low"), _hertz(request, "high")
    if low is None or high is None or low > high:
        raise Problem("bad_number", "Choose a lower and upper frequency in hertz, in order.")
    after = _number(request, "after") or 0
    # A call of unknown length is evidence only at its start. Do not assume a maximum
    # duration: an earlier call can cover the whole visit. Neither touching edge counts.
    async with _open(request) as conn:
        rows = await _rows(
            conn,
            """SELECT e.t,e.freq_hz,e.seconds,p.name AS type FROM radio.event e
            LEFT JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE e.kind='call' AND e.freq_hz BETWEEN %(low)s AND %(high)s
                AND e.t<%(end)s AND (e.t>=%(start)s OR
                    e.t+e.seconds*interval '1 second'>%(start)s)
            ORDER BY e.t DESC,e.freq_hz DESC,e.id DESC LIMIT 51 OFFSET %(after)s""",
            {"low": low, "high": high, "start": start, "end": end, "after": after},
        )
    return JSONResponse({"calls": rows[:50], "after": after + 50 if len(rows) > 50 else None})


routes = [Route("/sweep/possible-calls", possible_matches)]

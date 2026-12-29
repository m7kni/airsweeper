"""Read the viewer's local reference plan independently of survey results."""

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper import packs, taxonomy
from airsweeper.viewer.api.summary import _hertz
from airsweeper.viewer.errors import Problem


def bands(request: Request) -> JSONResponse:
    """Return whole reference ranges intersecting the visible half-open interval."""
    low = _hertz(request, "low")
    high = _hertz(request, "high")
    if low is None or high is None or low >= high:
        raise Problem("bad_range", "Give a lower and a higher frequency in Hz.")
    plan: packs.BandPlan = request.app.state.settings.reference_plan
    known = taxonomy.load()
    rows = []
    for band in plan.bands:
        if band.high_hz <= low or band.low_hz >= high:
            continue
        types = []
        for key in band.types:
            item = known[key]
            types.append({"id": key, "label": item.label, "family": item.family, "kind": item.kind})
        rows.append(
            {
                "low_hz": band.low_hz,
                "high_hz": band.high_hz,
                "name": band.name,
                "types": types,
                "raster_hz": band.raster_hz,
                "source": band.source,
            }
        )
    return JSONResponse({"country": plan.country, "bands": rows})


routes = [Route("/bands", bands)]

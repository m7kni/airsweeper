"""Serve the optional local PMTiles archive. No path comes from the request."""

from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Route


def archive(request: Request) -> Response:
    """Read the map by byte range, or return no content for a plain grid."""
    path = request.app.state.settings.map_file
    try:
        if path and path.is_file():
            with path.open("rb") as source:
                if source.read(8) == b"PMTiles\x03":
                    return FileResponse(
                        path,
                        media_type="application/vnd.pmtiles",
                        headers={"cache-control": "private, no-cache"},
                    )
    except OSError:
        pass  # The map may be offline even when the rest of the viewer is working.
    return Response(status_code=204)


routes = [Route("/map.pmtiles", archive)]

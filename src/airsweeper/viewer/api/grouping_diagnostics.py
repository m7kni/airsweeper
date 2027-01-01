"""Read only the small, derived pause summaries from the last conversation build."""

from itertools import groupby
from operator import itemgetter

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.listen_conversations import VERSION
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.refresh import existing

_GAPS = "radio.conversation_gaps"
_WINDOWS = "radio.conversation_window"
_BUILD = "radio.conversation_build"
_MAX_BUCKETS = 8192
_LAST_HALF_SECOND = 120
_DEFAULT_PAUSE = 4  # For a mode absent from the current grouping rule's limits.


def _limit(mode: str, build: tuple | None) -> int | float | None:
    # A live override might be newer than these counts. Use the build's own snapshot.
    if not build or not isinstance(build[1], dict):
        return None
    version, limits = build
    seconds = limits.get(mode, _DEFAULT_PAUSE if version == VERSION else None)
    if isinstance(seconds, int | float) and not isinstance(seconds, bool) and 0 < seconds <= 60:
        return seconds
    return None


async def show(request: Request) -> JSONResponse:
    """Show aggregate inter-call pauses by mode and grouping reason, with applied pause limits."""
    async with _open(request) as conn:
        there = await existing(conn, _GAPS, _WINDOWS, _BUILD)
        if _GAPS not in there:
            return JSONResponse(
                {
                    "available": False,
                    "has_windows": None,
                    "build_version": None,
                    "truncated": False,
                    "histograms": [],
                }
            )
        build = None
        if _BUILD in there:
            build = await (
                await conn.execute("SELECT version,limits FROM radio.conversation_build WHERE one")
            ).fetchone()
        has_windows = None
        if _WINDOWS in there:
            # Do not read window times or their recording lists; we only need the empty state.
            has_windows = (
                await (
                    await conn.execute("SELECT 1 FROM radio.conversation_window LIMIT 1")
                ).fetchone()
            ) is not None
        rows = await (
            await conn.execute(
                """SELECT mode,reason,half_seconds,total FROM radio.conversation_gaps
               WHERE half_seconds BETWEEN 1 AND %s AND total>0
                 AND length(mode)<=64 AND length(reason)<=64
               ORDER BY mode,reason,half_seconds LIMIT %s""",
                (_LAST_HALF_SECOND + 1, _MAX_BUCKETS + 1),
            )
        ).fetchall()

    truncated = len(rows) > _MAX_BUCKETS
    omitted = rows.pop()[:2] if truncated else None
    histograms = [
        {
            "mode": mode,
            "reason": reason,
            "limit_seconds": _limit(mode, build),
            "buckets": [
                {"through_seconds": half / 2 if half <= _LAST_HALF_SECOND else None, "count": total}
                for _, _, half, total in buckets
            ],
        }
        for (mode, reason), buckets in groupby(rows, itemgetter(0, 1))
        if (mode, reason) != omitted  # Never show a partial series as if it were complete.
    ]
    return JSONResponse(
        {
            "available": True,
            "has_windows": has_windows,
            "build_version": build[0] if build else None,
            "truncated": truncated,
            "histograms": histograms,
        }
    )


routes = [Route("/calls/grouping-diagnostics", show)]

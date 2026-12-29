"""Read immutable survey groups independently of editable recording families."""

from uuid import UUID

from starlette.requests import Request
from starlette.responses import JSONResponse

from airsweeper.viewer.api.changes import _number
from airsweeper.viewer.api.summary import _open, _rows
from airsweeper.viewer.errors import Problem

_PAGE = 50


async def survey_groups(request: Request) -> JSONResponse:
    """Page through groups or their members, always within one import."""
    query = request.query_params
    try:
        snapshot = UUID(query["snapshot"]) if "snapshot" in query else None
    except ValueError as error:
        raise Problem("bad_snapshot", "Choose a saved survey.") from error
    number = _number(request, "number", 0, 999_999_999) if "number" in query else None
    offset = _number(request, "after", 0, 100_000)
    if (number is not None or offset) and not snapshot:
        raise Problem("bad_snapshot", "Choose a saved survey first.")
    async with _open(request) as conn:
        saved = await _rows(
            conn,
            """SELECT id::text snapshot,imported,g.ungrouped,
            (SELECT count(*) FROM viewer_derived.survey_group WHERE sweep=id) total
            FROM viewer_derived.sweep LEFT JOIN viewer_derived.survey_group_set g ON g.sweep=id
            WHERE (%(id)s::uuid IS NULL OR id=%(id)s)
            ORDER BY coalesce(republished,imported) DESC,id LIMIT 1""",
            {"id": snapshot},
        )
        if not saved:
            if snapshot:
                raise Problem("gone", "This survey has been removed.", 404)
            return JSONResponse({"survey": None, "groups": [], "after": None})
        survey = saved[0]
        groups = await _rows(
            conn,
            """SELECT number,size,signature,ARRAY(
                SELECT s.hz FROM viewer_derived.survey_member m
                JOIN viewer_derived.sweep_signal s ON s.sweep=m.sweep AND s.key=m.signal
                WHERE m.sweep=g.sweep AND m.number=g.number ORDER BY s.hz LIMIT 6
            ) frequencies FROM viewer_derived.survey_group g
            WHERE sweep=%(snapshot)s AND (%(number)s::bigint IS NULL OR number=%(number)s)
            ORDER BY size DESC,number LIMIT %(limit)s OFFSET %(offset)s""",
            {**survey, "number": number, "limit": _PAGE, "offset": offset if number is None else 0},
        )
        if number is not None and not groups:
            raise Problem("gone", "This group is not in the selected survey.", 404)
        if number is None:
            more = offset + _PAGE < survey["total"]
        else:
            more = offset + _PAGE < groups[0]["size"]
            groups[0]["signals"] = await _rows(
                conn,
                """SELECT s.key::text,s.hz,s.heard FROM viewer_derived.survey_member m
                JOIN viewer_derived.sweep_signal s ON s.sweep=m.sweep AND s.key=m.signal
                WHERE m.sweep=%(snapshot)s AND m.number=%(number)s ORDER BY s.hz,s.position
                LIMIT %(limit)s OFFSET %(offset)s""",
                {**survey, "number": number, "limit": _PAGE, "offset": offset},
            )
    return JSONResponse(
        {"survey": survey, "groups": groups, "after": offset + _PAGE if more else None}
    )

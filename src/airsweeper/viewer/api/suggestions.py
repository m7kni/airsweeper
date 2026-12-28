"""Possible names stay apart from the names that the owner has chosen."""

from typing import Any

from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem


async def suggestions(request: Request) -> JSONResponse:
    """List open suggestions, match item identities and tunings, or give evidence for one subject."""
    subject = request.query_params.get("subject")
    matches = request.query_params.getlist("match")
    if subject is not None and matches:
        raise Problem("bad_target", "Choose one subject or a list of matches.")
    wanted = [str(ids.Identity.parse(s)) for s in matches]
    if subject is not None:
        subject = str(ids.Identity.parse(subject))
    reply: dict[str, Any] = {
        "writable": bool(request.app.state.settings.edit_dsn),
        "suggestions": [],
    }
    async with (
        tables(request.app.state.db.read()) as conn,
        conn.cursor(row_factory=dict_row) as rows,
    ):
        # A read-only search copy can serve identity pages without any edit schema.
        if not await refresh.existing(conn, "viewer.name_target"):
            if matches:
                return JSONResponse(reply)
            raise Problem("not_migrated", "Run the viewer migration to use suggestions.", 503)
        await rows.execute(
            """SELECT t.subject,t.uses,t.frames,n.name,
                count(c.id) AS count,(array_agg(c.proposal->>'name' ORDER BY c.priority))[1] AS possible
            FROM viewer.name_target t LEFT JOIN viewer.name n ON n.identity=t.subject
            LEFT JOIN viewer.open_candidate c ON c.subject=t.subject
            WHERE (%(subject)s::text IS NULL OR t.subject=%(subject)s)
                AND (NOT %(matching)s OR t.subject=ANY(%(matches)s) OR t.tunings && %(matches)s::text[])
            GROUP BY t.subject,n.name
            HAVING count(c.id)>0 OR (%(matching)s AND n.name IS NOT NULL)
            ORDER BY t.uses DESC,t.frames DESC,t.subject""",
            {"subject": subject, "matching": bool(matches), "matches": wanted},
        )
        found = await rows.fetchall()
        if subject and found:
            await rows.execute(
                """SELECT id::text,proposal FROM viewer.open_candidate
                WHERE subject=%s ORDER BY priority""",
                (subject,),
            )
            found[0]["candidates"] = [row["proposal"] | {"id": row["id"]} async for row in rows]
    return JSONResponse(reply | {"suggestions": found})


async def decide(request: Request) -> JSONResponse:
    """Refuse this evidence or save the proposed or edited name as a guarded hand edit."""
    asked = await body(request)
    action = asked.get("action")
    if action not in ("accept", "refuse") or asked.keys() - (
        {"action", "value"} if action == "accept" else {"action"}
    ):
        raise Problem("bad_action", "Accept or refuse one suggestion.")
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        row = await (
            await conn.execute(
                "SELECT subject,fingerprint,proposal FROM viewer.open_candidate WHERE id=%s",
                (request.path_params["id"],),
            )
        ).fetchone()
        if row is None:
            raise Problem("stale", "This suggestion has changed or closed. Refresh Names.", 409)
        subject, fingerprint, proposal = row
        if action == "refuse":
            await conn.execute("INSERT INTO viewer.name_refusal VALUES(%s)", (fingerprint,))
            return JSONResponse({"refused": True})
        if proposal["context_only"]:
            raise Problem("context_only", "This is background information only.")
        value = asked.get("value", proposal["name"])
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 120
            or not value.isprintable()
        ):
            raise Problem("bad_name", "Give a name of up to 120 characters.")
        change = await store.save(conn, store.Edit("name", value, subject), [None], was=None)
        return JSONResponse(await store.details(conn, change))


routes = [
    Route("/edits/suggestions", suggestions),
    Route("/edits/suggestions/{id:uuid}", decide, methods=["POST"]),
]

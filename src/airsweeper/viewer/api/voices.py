"""Private labels and owner controls. No acoustic data reaches the browser."""

from uuid import UUID

from psycopg.rows import dict_row
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import files, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.errors import Problem


async def attach(conn, rows, calls, group):
    """Attach turns only to the current clear original in this conversation."""
    if not group or not await refresh.existing(conn, "radio.voice_turn"):
        return
    eligible = {
        row["id"]: call
        for row, call in zip(rows, calls, strict=True)
        if not row["encrypted"] and not row["original"]
    }
    if not eligible:
        return
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT e.id FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            JOIN radio.call c ON c.event_id=e.id
            WHERE e.id=ANY(%s) AND EXISTS (SELECT FROM radio.voice_forgotten f
                WHERE f.recording=r.uid AND f.span && radio.voice_span(e.t,e.seconds,c.audio_seconds))""",
            (list(eligible),),
        )
        async for row in cursor:
            eligible[row["id"]]["voice_matching_off"] = True
        await cursor.execute(
            """SELECT t.event_id,t.conversation,t.label,t.first_sample,t.stop_sample,
            p.id::text AS profile,p.name FROM radio.voice_turn t
            JOIN radio.conversation_members m ON m.call=t.event_id
                AND m.conversation=t.conversation AND m.copy_of IS NULL
            CROSS JOIN LATERAL (SELECT * FROM radio.event
                WHERE id=t.event_id AND kind='call' OFFSET 0) e
            JOIN radio.protocol a ON a.id=e.protocol_id
            LEFT JOIN radio.voice_profile p ON p.id=t.profile AND p.freq_hz=e.freq_hz AND p.protocol=a.name
            CROSS JOIN radio.voice_policy v
            WHERE t.event_id=ANY(%s) AND t.label IS NOT NULL
            AND v.enabled AND v.configured AND e.freq_hz<>ALL(v.exclude_hz || v.blocked_hz)
            AND a.name<>ALL(v.exclude_protocols || v.blocked_protocols)
            ORDER BY t.event_id,t.ordinal""",
            (list(eligible),),
        )
        sources = group.get("speaker_groups", {group["conversation"]: 1})
        async for turn in cursor:
            source = turn.pop("conversation")
            if source not in sources:
                continue
            if len(sources) > 1:
                turn["label"] = f"{turn['label']} (group {sources[source]})"
            eligible[turn.pop("event_id")].setdefault("turns", []).append(turn)


async def policy(request):
    """Show local voice comparison controls, without listing identities."""
    async with request.app.state.db.read() as conn:
        if not await refresh.existing(conn, "radio.voice_policy"):
            return JSONResponse({"available": False})
        async with conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute("""SELECT enabled,exclude_hz,exclude_protocols,
                configured,blocked_hz,blocked_protocols FROM radio.voice_policy""")
            row = await cursor.fetchone()
    return JSONResponse(
        {"available": True, "writable": bool(request.app.state.settings.edit_dsn), **row}
    )


def _profile(given):
    try:
        return UUID(str(given["profile"]))
    except ValueError as error:
        raise Problem("bad_voice", "Choose a profile.") from error


def _frequency(given):
    hz = given["freq_hz"]
    if type(hz) is not int or not 0 < hz < 2**63:
        raise Problem("bad_voice", "Choose a channel in whole Hz.")
    return hz


async def _purge(conn, given):
    match given:
        case {"purge": "all"} if len(given) == 1:
            where, args = "true", ()
        case {"purge": "profile", "profile": _} if len(given) == 2:
            where, args = "p.id=%s", (_profile(given),)
        case {"purge": "channel", "freq_hz": _} if len(given) == 2:
            where, args = "p.freq_hz=%s", (_frequency(given),)
        case _:
            raise Problem("bad_voice", "Choose a profile, one channel or all profiles.")
    # Deleting the profile leaves only its recording ranges in voice_forgotten.
    await conn.execute(f"DELETE FROM radio.voice_profile p WHERE {where}", args)


async def _toggle(conn, given):
    enabled = given["enabled"]
    if not isinstance(enabled, bool):
        raise Problem("bad_voice", "Choose on or off.")
    if given.keys() == {"enabled"}:
        await conn.execute("UPDATE radio.voice_policy SET enabled=%s", (enabled,))
        return
    if given.keys() == {"enabled", "freq_hz"}:
        column, value = "exclude_hz", _frequency(given)
    elif (
        given.keys() == {"enabled", "protocol"}
        and isinstance(given["protocol"], str)
        and given["protocol"] in files.AUDIBLE
    ):
        column, value = "exclude_protocols", given["protocol"]
    else:
        raise Problem("bad_voice", "Choose a channel or a supported protocol.")
    await conn.execute(
        f"""UPDATE radio.voice_policy SET {column}=CASE
        WHEN %s THEN array_remove({column},%s) WHEN %s=ANY({column}) THEN {column}
        ELSE array_append({column},%s) END""",
        (enabled, value, value, value),
    )


async def change(request):
    """Name or purge private profiles, or change a comparison setting."""
    given = await body(request)
    async with tables(request.app.state.db.edit()) as conn:
        if given.keys() == {"profile", "name"} and isinstance(given["name"], str):
            name = given["name"].strip()
            if len(name) > 80 or not name.isprintable():
                raise Problem("bad_voice", "Use up to 80 printable characters.")
            result = await conn.execute(
                "UPDATE radio.voice_profile SET name=%s WHERE id=%s",
                (name or None, _profile(given)),
            )
            if not result.rowcount:
                raise Problem("missing_voice", "This voice profile is no longer stored.", 404)
        else:
            # A pass already measuring a conversation will discard its result.
            await conn.execute("UPDATE radio.voice_policy SET revision=revision+1")
            if "purge" in given:
                await _purge(conn, given)
            elif "enabled" in given:
                await _toggle(conn, given)
            else:
                raise Problem("bad_voice", "Choose a profile or a setting.")
    return JSONResponse({"saved": True})


routes = [Route("/calls/voices", policy), Route("/calls/voices", change, methods=["POST"])]

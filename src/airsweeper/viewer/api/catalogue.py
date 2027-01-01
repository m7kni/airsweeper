"""The type guide, local counts and the owner's separate, dated catalogues."""

from __future__ import annotations

import asyncio
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any

import numpy as np
from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper import synth, taxonomy
from airsweeper.viewer import files, references, refresh
from airsweeper.viewer.api import collections, media
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh import summaries
from airsweeper.web import plates

type Record = dict[str, Any]

_FORMATS = {
    ".png": "image/png",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".sigmf-meta": "application/json",
    ".sigmf-data": "application/octet-stream",
    ".py": "application/octet-stream",
}
_MISSING = "This entry is not in the catalogue."


def _personal() -> Record:
    return {"name": "", "note": "", "favourite": False, "links": {}, "revision": None}


def _illustrated(key: str) -> bool:
    # Keep a long or wide generator off the interactive server.
    gen = synth.generators().get(key)
    return gen is not None and gen.rate_hz * gen.min_seconds <= 1_000_000


def _guide(key: str) -> Record:
    known = taxonomy.load().get(key)
    facts = {}
    if known and known.widths_hz:
        low, high = known.widths_hz
        facts["Usual width"] = f"{low:,} to {high:,} Hz"
    if known and known.waveform:
        facts["Shape"] = ", ".join(w.replace("_", " ") for w in sorted(known.waveform))
    return {
        "id": "type:" + key,
        "type": key,
        "name": title(key),
        "category": known.kind if known else "signal",
        "description": known.description
        if known
        else "The decoder reported this type. Open an item to see its checks.",
        "reason": known.reason if known else "",
        "measurements": facts,
        "count": 0,
        "illustrated": _illustrated(key),
        "examples": [],
    }


async def _types(conn: AsyncConnection, wanted: str | None = None) -> tuple[Record, list[Record]]:
    types = {key: _guide(key) for key in taxonomy.load() if not wanted or wanted == key}
    # The hourly summary includes copies and routine frames. Never count the raw event table here.
    if not await refresh.existing(conn, "viewer_derived.channel"):
        return {"loading": True, "refreshed": None}, list(types.values())
    age = await refresh.status(conn, summaries.CHANNELS)
    rows = await conn.execute(
        """SELECT lower(protocol),sum(events)::bigint,min(first_t),max(last_t),max(best_snr_db),
           count(DISTINCT freq_hz), min(freq_hz),max(freq_hz)
           FROM viewer_derived.channel WHERE protocol<>'' AND (%s::text IS NULL OR lower(protocol)=%s)
           GROUP BY 1""",
        (wanted, wanted),
    )
    async for key, n, first, last, best, channels, low, high in rows:
        if key not in types:
            types[key] = _guide(key)
        row = types[key]
        row.update(count=n, first=stamp(first), last=stamp(last), strength=best)
        row.update(low_hz=low, high_hz=high)
        row["measurements"]["Channels heard"] = f"{channels:,}"
        row["measurements"]["Lowest frequency"] = f"{low:,} Hz"
        row["measurements"]["Highest frequency"] = f"{high:,} Hz"
        if best is not None:
            row["measurements"]["Best signal above noise"] = f"{best:.1f} dB"
    return age, list(types.values())


async def _entry(conn: AsyncConnection, key: str) -> Record:
    if key.startswith("type:") and key[5:]:
        age, rows = await _types(conn, key[5:])
        if rows:
            return rows[0] | age
    else:
        item = await (
            await conn.execute(
                "SELECT source,slug,detail FROM viewer.catalogue_entry WHERE id::text=%s",
                (key,),
            )
        ).fetchone()
        if item:
            return {**item[2], "id": key, "source": item[0], "slug": item[1]}
    raise Problem("no_entry", _MISSING, 404)


async def index(request: Request) -> JSONResponse:
    """List signal types, reception counts and dated entries. Export includes full examples."""
    export = "export" in request.query_params
    async with tables(request.app.state.db.read()) as conn:
        age, entries = await _types(conn)
        ready = await refresh.existing(conn, "viewer.catalogue_entry")
        edits = {}
        if ready:
            rows = await conn.execute(
                "SELECT subject,value FROM viewer.edit WHERE kind='catalogue' AND source='hand'"
            )
            edits = {key: value async for key, value in rows}
            imported = await conn.execute(
                "SELECT id::text,source,slug,detail FROM viewer.catalogue_entry WHERE NOT reception ORDER BY source,slug"
            )
            async for key, source, slug, detail in imported:
                entries.append({**detail, "id": key, "source": source, "slug": slug})
        for one in entries:
            one["personal"] = edits.get(one["id"], _personal())
        await collections.check_links(conn, entries)
    for one in entries:
        personal = one["personal"]
        examples = one["examples"]
        one["unlinked"] = (
            0
            if references.reference(one)
            else len(examples) - len(personal["links"]) + len(one.get("missing", []))
        )
        one["preview"] = any(
            e["files"].keys() & {"audio", "long", "burst", "thumb"} for e in examples
        )
        one["audio"] = any("audio" in e["files"] for e in examples)
        if not export:
            thumbnail = next(
                (
                    e["files"][role]
                    for role in ("thumb", "burst", "long", "eye")
                    for e in examples
                    if role in e["files"]
                ),
                None,
            )
            if thumbnail and "examples" in request.app.state.settings.roots:
                one["thumbnail"] = thumbnail
            for field in ("examples", "methods", "measurements", "warnings", "downloads"):
                one.pop(field, None)
    headers = {"Content-Disposition": 'attachment; filename="catalogue.json"'} if export else {}
    return JSONResponse(
        {
            **age,
            "entries": entries,
            "writable": bool(ready and request.app.state.settings.edit_dsn),
        },
        headers=headers,
    )


async def show(request: Request) -> JSONResponse:
    """Read measurements, examples and the owner's notes without resolving a file path."""
    key = request.path_params["entry"]
    async with tables(request.app.state.db.read()) as conn:
        entry = await _entry(conn, key)
        ready = await refresh.existing(conn, "viewer.catalogue_entry")
        old = await collections.current(conn, "catalogue", key) if ready else None
        entry["personal"] = old or _personal()
        await collections.check_links(conn, [entry])
    return JSONResponse(
        {
            **entry,
            "writable": bool(
                ready and request.app.state.settings.edit_dsn and not references.reference(entry)
            ),
        }
    )


async def edit(request: Request) -> JSONResponse:
    """Save a personal name, note, star and explicit matches by example number."""
    key = request.path_params["entry"]
    value = await body(request)
    check = collections.require
    check(value.keys() == _personal().keys())
    revision = value.pop("revision")
    value["name"] = collections.text(value["name"], 300)
    value["note"] = collections.text(value["note"], 8000)
    links = value["links"]
    check(isinstance(links, dict) and isinstance(value["favourite"], bool))
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        entry = await _entry(conn, key)
        if references.reference(entry):
            raise Problem("read_only", "Reference snapshots are read-only.", 403)
        old = await collections.current(conn, "catalogue", key)
        choices = {str(i) for i in range(len(entry["examples"]))}
        check(links.keys() <= choices)
        added = set()
        for index, item in links.items():
            check(isinstance(item, dict) and item.keys() == {"key", "recording"})
            if not old or old["links"].get(index) != item:
                added.add(collections.pair(item))
        check(added == await store._there(conn, added))
        return await collections.save(conn, "catalogue", key, value, old, revision)


@lru_cache(maxsize=16)
def _synthesise(key: str) -> tuple[bytes, bytes]:
    gen = synth.generators()[key]
    wave = gen.make(np.random.default_rng(17), gen.min_seconds)
    trace = np.angle(wave[1:] * wave[:-1].conj())
    return plates.plot(wave, 192, 640), plates.wav(trace, round(gen.rate_hz))


async def example(request: Request) -> Response:
    """Show an invented signal or let the listener hear its frequency changes."""
    key = request.path_params["entry"]
    extension = request.path_params["extension"]
    if not key.startswith("type:") or extension not in ("png", "wav") or not _illustrated(key[5:]):
        raise Problem("no_example", "There is no illustration of this type.", 404)
    picture, audio = await asyncio.to_thread(_synthesise, key[5:])
    return Response(picture if extension == "png" else audio, media_type=_FORMATS["." + extension])


async def original(request: Request) -> Response:
    """Read a published example by id. Sample data and metadata share one download stem."""
    state = request.app.state
    async with tables(state.db.read()) as conn:
        row = await (
            await conn.execute(
                "SELECT location,stem FROM viewer.catalogue_file WHERE id=%s",
                (request.path_params["id"],),
            )
        ).fetchone()
    if not row:
        raise Problem("no_file", "This example is no longer here.", 404)
    location, stem = row
    root = state.settings.roots.get("examples")
    if not root or not location.startswith(root.prefix.rstrip("/") + "/"):
        raise Problem("no_folder", "The example folder is not set up.", 404)
    parts = tuple(location[len(root.prefix.rstrip("/")) + 1 :].split("/"))
    suffix = PurePosixPath(location).suffix
    if suffix not in _FORMATS or any(p in ("", ".", "..") or "\0" in p for p in parts):
        raise Problem("file_refused", "This is not an example file.", 403)
    if not hasattr(state, "example_files"):
        state.example_files = files.Lane()
    found = await state.example_files.run(lambda step: files._load(root.folder, parts, None, step))
    reply = media.stream(request, found, _FORMATS[suffix])
    if suffix in (".sigmf-meta", ".sigmf-data", ".py"):
        reply.headers["Content-Disposition"] = f'attachment; filename="{stem.hex}{suffix}"'
    return reply


routes = [
    Route("/catalogue", index),
    Route("/catalogue/{entry}", show),
    Route("/catalogue/{entry}", edit, methods=["POST"]),
    Route("/catalogue/{entry}/example.{extension}", example),
    Route("/catalogue/files/{id:uuid}", original),
]

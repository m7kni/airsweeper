"""Blind listening tests. Only an explicit results request reveals completed answers."""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import secrets
from collections import OrderedDict
from collections.abc import Buffer
from contextlib import ExitStack
from dataclasses import replace
from io import BufferedRandom
from tempfile import TemporaryFile
from typing import Any
from uuid import UUID
from zipfile import ZipFile, ZipInfo

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from airsweeper.viewer import content, export, files, listening, paging, refresh
from airsweeper.viewer.api import media
from airsweeper.viewer.api.changes import _uuid, body, tables
from airsweeper.viewer.api.search import _filter, _there
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.listening_benchmark import ALLOWED as _ALLOWED
from airsweeper.viewer.listening_benchmark import (
    ANSWERED,
    dataset,
)
from airsweeper.viewer.listening_benchmark import CALL as _CALL
from airsweeper.viewer.query import conversations, search

Row = dict[str, Any]
_SOUND = ("sound", "ratings")
_POOL = f"""FROM viewer.selection_item s {_CALL}
    WHERE s.selection=%(selection)s AND c.mp3<>''"""
_READING = "t.state IN ('done','no speech')"
_AUDIBLE = sorted(files.AUDIBLE)
_WAV_CACHE_BYTES = 16 << 20
_WAV_CACHE_ENTRIES = 64

# Scope reuse to a blind slot. Reusing a render across tests could give away the
# variant by timing. The source digest and recipe must still match on every hit.
type _WavKey = tuple[UUID, int, int, str, str]


class _WavReplySpace(files.Space):
    """A reply holds the WAV's reservation without charging for the bytes again."""

    def __init__(self, shared: files.Space) -> None:
        super().__init__(0)
        self._shared: files.Space | None = shared

    def free(self) -> None:
        # media.stream closes this reply, not the reservation still owned by the
        # cache or by another reply. Space frees the charge at its last reference.
        self._shared = None

    __del__ = free


class _Wavs:
    """A viewer-only LRU, with nothing written to disk or sent to the browser as cacheable."""

    def __init__(self) -> None:
        self._saved: OrderedDict[_WavKey, files.Audio] = OrderedDict()
        self._bytes = 0

    def get(self, key: _WavKey) -> files.Audio | None:
        if found := self._saved.get(key):
            self._saved.move_to_end(key)
        return found

    def keep(self, key: _WavKey, data: bytes) -> files.Audio:
        if found := self.get(key):  # another request may have rendered it in the meantime
            return found
        size = len(data)
        fits = size <= _WAV_CACHE_BYTES
        if fits:
            while self._bytes + size > _WAV_CACHE_BYTES or len(self._saved) >= _WAV_CACHE_ENTRIES:
                self._bytes -= self._saved.popitem(last=False)[1].size
        # Each active reply holds a reference to this reservation, even after eviction.
        space = files.Space(size)
        found = files.Audio(size, hashlib.sha256(data).hexdigest(), False, bytearray(data), space)
        if fits:
            self._saved[key] = found
            self._bytes += size
        return found


async def pool(request: Request) -> JSONResponse:
    """Fix selected items or the matching calls of a search or conversation list."""
    asked = await body(request)
    async with tables(request.app.state.db.edit(25)) as conn:
        await _there(conn)
        if "items" in asked:
            if asked.keys() != {"items"}:
                raise Problem("bad_pool", "Give items or a search.")
            selection = await export.fix(conn, asked["items"])
        else:
            given, _ = _filter(asked)
            marker = asked.get("marker")
            if not isinstance(marker, str | None) or asked.keys() - {
                "q",
                "filter",
                "zone",
                "mode",
                "marker",
                "conversations",
            }:
                raise Problem("bad_pool", "Give the search filters and list marker.")
            if given.kinds and "call" not in given.kinds:
                raise Problem("no_calls", "Choose a search that includes calls.")
            freeze = conversations.freeze if asked.get("conversations") is True else search.freeze
            selection, _ = await freeze(conn, replace(given, kinds=("call",)), marker)
    return JSONResponse({"selection": str(selection)}, 201)


async def options(request: Request) -> JSONResponse:
    """Count eligible calls and list the models with completed readings in this selection."""
    params = {"selection": request.path_params["selection"], "audible": _AUDIBLE}
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        [(size,)] = await (await conn.execute(f"SELECT count(*) {_POOL}", params)).fetchall()
        models = []
        if size and await refresh.existing(conn, "radio.transcript"):
            rows = await conn.execute(
                f"""SELECT DISTINCT t.model FROM transcript t JOIN
                    (SELECT s.key {_POOL}) chosen ON chosen.key=t.event_key
                    WHERE {_READING} ORDER BY 1""",
                params,
            )
            models = [model async for (model,) in rows]
    settings = request.app.state.settings
    versions = list(listening.VERSIONS)
    if settings.cleaner and settings.copies:
        versions.append(listening.CLEANED)
    return JSONResponse({"calls": size, "models": models, "versions": versions})


def _settings(asked: Row) -> tuple[str, str, int, int, list[str]]:
    kind = asked.get("kind")
    size, seed = asked.get("size"), asked.get("seed", secrets.randbits(32))
    name, options = asked.get("name", ""), asked.get("options", [])
    if kind not in ("transcript", "words", *_SOUND) or not isinstance(name, str) or len(name) > 100:
        raise Problem("bad_test", "Choose a test and a name of up to 100 characters.")
    if type(size) is not int or not 1 <= size <= 200:
        raise Problem("bad_size", "Choose between 1 and 200 calls.")
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise Problem("bad_seed", "Use a whole seed from 0 to 4294967295.")
    if (
        not isinstance(options, list)
        or not all(isinstance(o, str) and o for o in options)
        or len(set(options)) != len(options)
        or len(options) > 9
    ):
        raise Problem("bad_options", "Choose up to nine different options.")
    if kind in _SOUND and (
        len(options) != 3 or set(options) - {*listening.VERSIONS, listening.CLEANED}
    ):
        raise Problem("bad_versions", "Choose three different sound versions.")
    if kind == "transcript" and len(options) < 2:
        raise Problem("bad_models", "Choose at least two models.")
    return name.strip(), kind, size, seed, sorted(options)


async def _sample(
    conn: AsyncConnection, selection: UUID, kind: str, options: list[str], seed: int, size: int
) -> list[Row]:
    models = [] if kind in _SOUND else options
    # Rank the entire eligible set before the limit. The recorded order remains
    # authoritative if the pool or the speech models change after the draw.
    condition = ""
    readings = "'[]'::jsonb"
    if models:
        if not await refresh.existing(conn, "radio.transcript"):
            raise Problem("no_models", "This search copy has no readings by model.")
        match = f"""FROM transcript t WHERE t.event_key=s.key AND t.model=ANY(%(models)s)
            AND {_READING}"""
        condition = f"AND (SELECT count(*) {match})=%(needed)s"
        readings = f"""(SELECT jsonb_agg(jsonb_build_array(t.model,t.version,t.text)
            ORDER BY t.model) {match})"""
    elif kind in _SOUND:
        condition = "AND (e.seconds IS NULL OR e.seconds<=120)"
    query = f"""SELECT s.recording,s.key,p.name,e.snr_db,r.path,c.mp3,e.fields,{readings}
        {_POOL} {condition}
        ORDER BY md5(%(seed)s::text || '/' || s.key || '/' || s.recording::text),
            s.key,s.recording LIMIT %(size)s"""
    rows = await conn.execute(
        query.encode(),
        {
            "selection": selection,
            "models": models,
            "needed": len(models),
            "seed": seed,
            "size": size,
            "audible": sorted(files.ANALOGUE)
            if kind in _SOUND and listening.CLEANED in options
            else _AUDIBLE,
        },
    )
    rng = random.Random(seed)
    sample = []
    async for recording, key, mode, snr, path, mp3, fields, heard in rows:
        grouped: dict[str, Row] = {}
        for model, version, text in heard:
            safe = content.words({"path": path, "mp3": mp3, "fields": fields}, text)
            if safe == content.STORED:
                raise Problem("stored_name", "A reading names a stored file. Narrow the selection.")
            words = listening.normal(safe or "")
            one = grouped.setdefault(words, {"text": words, "models": [], "versions": {}})
            one["models"].append(model)
            one["versions"][model] = version
        choices = [{"models": [o]} for o in options] if kind in _SOUND else list(grouped.values())
        rng.shuffle(choices)
        sample.append(
            {
                "recording": recording,
                "key": key,
                "mode": mode,
                "snr": snr if snr is not None and math.isfinite(snr) else None,
                "choices": Jsonb(choices),
            }
        )
    if len(sample) < size:
        raise Problem(
            "too_few",
            f"Only {len(sample)} calls fit these choices. Choose fewer calls or different options.",
        )
    return sample


async def start(request: Request) -> JSONResponse:
    """Draw and save the blind order. A seed can repeat a draw from the same pool."""
    asked = await body(request)
    name, kind, size, seed, options = _settings(asked)
    settings = request.app.state.settings
    if (
        kind in _SOUND
        and listening.CLEANED in options
        and not (settings.cleaner and settings.copies)
    ):
        raise Problem("cleaning_off", "Cleaning is not set up on this viewer.")
    async with tables(request.app.state.db.edit(25)) as conn:
        await _there(conn)
        sample = await _sample(conn, _uuid(asked.get("selection")), kind, options, seed, size)
        rows = await conn.execute(
            "INSERT INTO viewer.listening_test(name,kind,seed) VALUES(%s,%s,%s) RETURNING id",
            (name, kind, seed),
        )
        [(key,)] = await rows.fetchall()
        async with conn.cursor() as cursor:
            await cursor.executemany(
                """INSERT INTO viewer.listening_round(test,place,recording,key,mode,snr_db,choices)
                VALUES(%(test)s,%(place)s,%(recording)s,%(key)s,%(mode)s,%(snr)s,%(choices)s)""",
                [dict(one, test=key, place=i) for i, one in enumerate(sample, 1)],
            )
    return JSONResponse({"id": str(key)}, 201)


_INFO = """SELECT t.id,t.name,t.kind,t.made,t.revision,t.seed,count(s.place),count(s.answer)
    FROM viewer.listening_test t JOIN viewer.listening_round s ON s.test=t.id"""


def _info(row: tuple) -> Row:
    key, name, kind, made, revision, seed, total, done = row
    return {
        "id": str(key),
        "name": name,
        "kind": kind,
        "made": paging.stamp(made),
        "revision": str(revision),
        "archived": seed is None,
        "total": total,
        "done": done,
    }


async def index(request: Request) -> JSONResponse:
    """List the owner's tests and progress without giving away any results."""
    async with tables(request.app.state.db.read()) as conn:
        found = await conn.execute(_INFO + " GROUP BY t.id ORDER BY t.made DESC,t.id")
        return JSONResponse(
            {
                "tests": [_info(row) async for row in found],
                "editable": bool(request.app.state.settings.edit_dsn),
            }
        )


async def _test(conn: AsyncConnection, key: UUID) -> tuple:
    rows = await conn.execute(_INFO + " WHERE t.id=%s GROUP BY t.id", (key,))
    if not (row := await rows.fetchone()):
        raise Problem("gone", "There is no such listening test.", 404)
    return row


async def _round(conn: AsyncConnection, key: UUID, place: int) -> tuple | None:
    await _there(conn)
    rows = await conn.execute(
        f"""SELECT s.key,s.recording,s.choices FROM viewer.listening_round s {_CALL}
        WHERE s.test=%(test)s AND s.place=%(place)s AND s.answer IS NULL AND c.mp3<>''""",
        {"test": key, "place": place, "audible": _AUDIBLE},
    )
    return await rows.fetchone()


async def show(request: Request) -> JSONResponse:
    """Resume at the next unanswered call. Never include source keys or names of options."""
    key = request.path_params["id"]
    async with tables(request.app.state.db.read()) as conn:
        info = _info(await _test(conn, key))
        row = None
        if info["done"] < info["total"]:
            place = info["place"] = info["done"] + 1
            row = await _round(conn, key, place)
            info["available"] = row is not None
            if row and info["kind"] == "transcript":
                info["texts"] = [one["text"] for one in row[2]]
    if (
        row
        and info["kind"] in _SOUND
        and any(choice["models"] == [listening.CLEANED] for choice in row[2])
    ):
        state = await request.app.state.files.audio_state(row[0], row[1].hex)
        info["available"] = state["cleaned"]["state"] == "available"
    return JSONResponse(info)


async def change(request: Request) -> JSONResponse:
    """Answer the current question or undo the last answer, only on the revision shown."""
    key, asked = request.path_params["id"], await body(request)
    async with tables(request.app.state.db.edit()) as conn:
        # Changing the revision first locks the whole test. A retry, even after an
        # undo, cannot apply an old answer to the next question.
        rows = await conn.execute(
            """UPDATE viewer.listening_test SET revision=gen_random_uuid()
            WHERE id=%s AND revision=%s AND seed IS NOT NULL RETURNING id""",
            (key, _uuid(asked.get("revision"))),
        )
        if not await rows.fetchone():
            raise Problem("stale", "This test has changed or is archived. Reload it.", 409)
        info = _info(await _test(conn, key))
        if request.url.path.endswith("/undo"):
            if not info["done"]:
                raise Problem("empty", "There is no answer to undo.", 409)
            await conn.execute(
                "UPDATE viewer.listening_round SET answer=NULL,answered=NULL WHERE test=%s AND place=%s",
                (key, info["done"]),
            )
        else:
            place = asked.get("place")
            if type(place) is not int or place != info["done"] + 1 or place > info["total"]:
                raise Problem("wrong_place", "Reload the test to see the next call.", 409)
            row = await _round(conn, key, place)
            if not row and asked.get("verdict") != "skip":
                raise Problem("unavailable", "This call is no longer available.", 409)
            vote = await asyncio.to_thread(
                listening.answer, asked, info["kind"], row[2] if row else []
            )
            await conn.execute(
                "UPDATE viewer.listening_round SET answer=%s,answered=now() WHERE test=%s AND place=%s",
                (Jsonb(vote), key, place),
            )
    return JSONResponse({"saved": True})


async def sound(request: Request) -> Response:
    """Play one numbered version of the current call, through the ordinary audio gate."""
    key, place, slot = (request.path_params[name] for name in ("id", "place", "slot"))
    async with tables(request.app.state.db.read()) as conn:
        info = _info(await _test(conn, key))
        if place != info["done"] + 1 or place > info["total"]:
            raise Problem("no_sound", "This is not the current question.", 404)
        kind = info["kind"]
        row = await _round(conn, key, place)
    if not row or not 1 <= slot <= (3 if kind in _SOUND else 1):
        raise Problem("no_sound", "This sound is no longer available.", 404)
    item, recording, choices = row
    if kind not in _SOUND:
        return media.stream(request, await request.app.state.files.audio(item, recording.hex))
    recipe = choices[slot - 1]["models"][0]
    if recipe == listening.CLEANED:
        audio = await request.app.state.files.audio(item, recording.hex, cleaned=True)
    else:
        audio = await request.app.state.files.audio(item, recording.hex)
    # All requests still check the current round, audio permission and source bytes above.
    cache = getattr(request.app.state, "listening_wavs", None)
    if cache is None:
        cache = request.app.state.listening_wavs = _Wavs()
    lookup = (key, place, slot, audio.digest, recipe)
    made = cache.get(lookup)
    if made is None:
        data = await asyncio.to_thread(listening.version, audio.data, recipe)
        del audio  # stop charging for the source before reserving the rendered WAV
        made = cache.keep(lookup, data)
    reply = replace(made, space=_WavReplySpace(made.space))
    return media.stream(request, reply, "audio/wav")


async def results(request: Request) -> JSONResponse:
    """Reveal answered rounds only. An export downloads the same report as JSON."""
    key = request.path_params["id"]
    async with tables(request.app.state.db.read()) as conn:
        row = await _test(conn, key)
        info = _info(row)
        source = "FROM viewer.listening_round s"
        visible = ""
        if not info["archived"]:
            await _there(conn)
            # A missing source does not erase a saved judgement. Check protection
            # after joining so that a present, protected call cannot look missing.
            source += f""" LEFT JOIN recording r ON r.uid=s.recording
                LEFT JOIN {store.KEYED_EVENT.format(w="s")}
                LEFT JOIN call c ON c.event_id=e.id
                LEFT JOIN protocol p ON p.id=e.protocol_id"""
            visible = f"AND (e.id IS NULL OR (c.event_id IS NOT NULL AND {_ALLOWED}))"
        rows = await conn.execute(
            f"""SELECT s.place,s.mode,s.snr_db,s.key,s.recording,s.source_number,s.choices,s.answer,s.answered
                {source} WHERE s.test=%(test)s AND s.answer IS NOT NULL {visible}
                ORDER BY s.place""".encode(),
            {"test": key, "audible": _AUDIBLE},
        )
        rounds = [
            {
                "place": i,
                "mode": mode,
                "snr_db": snr,
                "key": item,
                "recording": rec.hex if rec else None,
                "source_number": number,
                "choices": choices,
                "answer": vote,
                "reference": listening.normal(listening.reference(vote, choices)),
                "answered": paging.stamp(when),
            }
            async for i, mode, snr, item, rec, number, choices, vote, when in rows
        ]
    report = {
        **info,
        "editable": bool(request.app.state.settings.edit_dsn),
        "seed": row[5],
        "rounds": rounds,
        **listening.scores(rounds),
    }
    headers = {}
    if "export" in request.query_params:
        headers["content-disposition"] = f'attachment; filename="listening-{key}.json"'
    return JSONResponse(report, headers=headers)


async def promote(request: Request) -> JSONResponse:
    """Promote the references shown, leaving prior corrections and missing calls alone."""
    key = request.path_params["id"]
    revision = _uuid((await body(request)).get("revision"))
    async with tables(request.app.state.db.edit(25)) as conn:
        await _there(conn)
        await store.lock(conn)
        test = await conn.execute(
            """SELECT id FROM viewer.listening_test WHERE id=%s AND revision=%s
                AND seed IS NOT NULL AND kind IN ('words','transcript') FOR UPDATE""",
            (key, revision),
        )
        if not await test.fetchone():
            raise Problem("stale", "Reload the test before promoting references.", 409)
        rows = await conn.execute(
            f"""SELECT s.key,s.recording,s.answer,s.choices FROM viewer.listening_round s {_CALL}
                WHERE s.test=%(test)s AND s.answer IS NOT NULL AND NOT EXISTS (
                    SELECT FROM viewer.correction d WHERE d.key=s.key AND d.recording=s.recording
                    AND d.field='transcript') ORDER BY s.place""",
            {"test": key, "audible": _AUDIBLE},
        )
        references = {
            (item, rec): text
            async for item, rec, vote, choices in rows
            if (text := listening.reference(vote, choices)) and listening.normal(text)
        }
        if not references:
            return JSONResponse({"count": 0, "change": None})
        located = await items.locate(conn, list(references))
        seq, change_id = await store.new_set(
            conn,
            {"kind": "correction", "subject": "transcript", "value": {"listening": str(key)}},
            "hand",
        )
        for place, text in references.items():
            edit = store.Edit("correction", text, "transcript")
            if place not in located or await store.write(conn, seq, edit, {located[place]: None}):
                raise Problem("stale", "A call changed. Reload the test and try again.", 409)
    return JSONResponse({"count": len(references), "change": str(change_id)})


async def leaderboard(request: Request) -> JSONResponse:
    """Reveal only answered transcript comparisons and typed references."""
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        rows = await conn.execute(f"SELECT s.answer,s.choices {ANSWERED}", {"audible": _AUDIBLE})
        scores = listening.leaderboard(await rows.fetchall())
    return JSONResponse({"models": scores})


# Leave room on the viewer's temporary volume for cleaning and clip indexes.
_BENCHMARK_TEMP_BYTES = 256 << 20


class _ArchiveOutput(BufferedRandom):
    """Count ZIP headers and the central directory as well as the dataset."""

    def write(self, data: Buffer, /) -> int:
        with memoryview(data) as view:
            if self.tell() + view.nbytes > _BENCHMARK_TEMP_BYTES:
                raise Problem("too_large", "Choose fewer calls for the benchmark.", 413)
            return super().write(view)


class _Download(StreamingResponse):
    def __init__(self, output: _ArchiveOutput, stack: ExitStack) -> None:
        super().__init__(
            iter(lambda: output.read(65536), b""),
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="benchmark.zip"',
                "Cache-Control": "no-store",
            },
        )
        self._cleanup = stack.pop_all()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A failed send can skip the response's background task.
        with self._cleanup:
            await super().__call__(scope, receive, send)


async def benchmark(request: Request) -> Response:
    """Download this test's verified references and original audio in a private ZIP."""
    query = request.query_params
    try:
        minimum = float(query["min_snr"]) if query.get("min_snr") else None
        maximum = float(query["max_snr"]) if query.get("max_snr") else None
    except ValueError as error:
        raise Problem("bad_snr", "Enter signal to noise ratios in dB.") from error
    state = request.app.state
    if not hasattr(state, "benchmark_slot"):
        state.benchmark_slot = asyncio.Lock()
    slot = state.benchmark_slot
    if slot.locked():
        raise Problem("benchmark_busy", "Another benchmark is downloading.", 503, retry=True)
    with ExitStack() as stack:
        await slot.acquire()
        stack.callback(slot.release)
        raw = stack.enter_context(TemporaryFile(buffering=0))
        output = stack.enter_context(_ArchiveOutput(raw))
        with ZipFile(output, "w") as archive:
            await dataset(
                state.db,
                state.files,
                lambda name, data: archive.writestr(ZipInfo(name), data),
                test=request.path_params["id"],
                mode=query.get("mode", ""),
                minimum=minimum,
                maximum=maximum,
                limit=min(state.settings.export_limit_bytes, _BENCHMARK_TEMP_BYTES),
            )
        output.seek(0)
        return _Download(output, stack)


routes = [
    Route("/listening", index),
    Route("/listening/leaderboard", leaderboard),
    Route("/listening/{id:uuid}/benchmark", benchmark),
    Route("/listening/pool", pool, methods=["POST"]),
    Route("/listening/pool/{selection:uuid}", options),
    Route("/listening", start, methods=["POST"]),
    Route("/listening/{id:uuid}", show),
    Route("/listening/{id:uuid}/answer", change, methods=["POST"]),
    Route("/listening/{id:uuid}/undo", change, methods=["POST"]),
    Route("/listening/{id:uuid}/{place:int}/audio/{slot:int}", sound),
    Route("/listening/{id:uuid}/results", results),
    Route("/listening/{id:uuid}/promote", promote, methods=["POST"]),
]

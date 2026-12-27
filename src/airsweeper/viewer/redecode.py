"""Read one generated paging clip again, apart from the viewer and its worker."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from functools import cache
from typing import Any

import numpy as np
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.viewer import jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.signal import Signals, Where
from airsweeper.viewer.settings import Settings

RATE = 48_000
LENGTH = 2000
KIND = "synthetic_clip"


def enabled(settings: Settings) -> bool:
    return (
        settings.synthetic_redecode
        and (os.environ.get("AIRSWEEPER_LISTEN") or settings.listen) in ("127.0.0.1", "::1")
        and bool(settings.edit_dsn)
    )


@cache
def _example() -> bytes:
    """Exact sample allow-list. No arbitrary clip, even in an opted-in viewer."""
    from airsweeper.synth.paging import adjacent_pages

    iq = adjacent_pages()
    padded = np.pad(iq, (0, 2 * RATE - iq.size))
    return np.rint(padded.view(np.float32) * 16384).astype("<i2").tobytes()


async def available(signals: Signals, where: Where) -> tuple[list[str], str]:
    """Apply the same item and whole-clip checks as a SigMF download."""
    found = await signals.clips(where)
    choices = [
        one["clip"]
        for one in found["clips"]
        if one["state"] == "available"
        and not one["partly_silent"]
        and one["rate_hz"] == RATE
        and one["bytes"] == 8 * RATE
    ]
    why = next(
        (e["message"] for e in found["why"]),
        "Only the two-second generated paging example can be read again.",
    )
    return choices, why


async def samples(signals: Signals, where: Where) -> bytes:
    choices, why = await available(signals, where)
    if where.clip not in choices:
        raise Problem("clip_refused", why, 403)
    download = await signals.data(where)
    if download.size != 8 * RATE:
        raise Problem("clip_changed", "The clip has changed.", 409)
    data = b"".join([part async for part in download.body])
    if data != await asyncio.to_thread(_example):
        raise Problem("not_example", "Only the generated paging example is allowed.", 403)
    return data


def _tuned(data: bytes, spec: dict[str, Any]) -> np.ndarray:
    iq = np.frombuffer(data, "<i2").astype(np.float32).view(np.complex64)
    per_ms = RATE // 1000
    part = iq[spec["start_ms"] * per_ms : spec["end_ms"] * per_ms]
    phase = -2j * np.pi * spec["offset_hz"] * np.arange(part.size) / RATE
    return (part * np.exp(phase)).astype(np.complex64)


def listen(data: bytes, spec: dict[str, Any]) -> str:
    """A fresh, quiet, mono listen. Never publish this as the item's original sound."""
    iq = _tuned(data, spec)
    if spec["mode"] == "FM":
        audio = np.angle(iq[1:] * iq[:-1].conj()) / np.pi
    else:
        audio = np.abs(iq) / 16384
        audio -= audio.mean()
    return base64.b64encode((audio * 0.15).astype("<f4").tobytes()).decode("ascii")


def _reader(name: str):
    from airsweeper.detectors.paging import Flex, Pocsag

    return {"pocsag": Pocsag, "flex": Flex}[name]()


def _read(data: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.model import Candidate, Certainty, Span

    reader = _reader(spec["decoder"])
    iq = _tuned(data, spec)
    if spec["mode"] == "inverted":
        iq = iq.conj()
    seconds = len(iq) / RATE
    times = (Span(0, seconds),)
    source = Candidate(1, -6000, 6000, 0, 0, 0, 1, times)
    channel = Channel(source, RATE, iq, times, 0)
    result: dict[str, Any] = {"version": reader.version, "checked": "no match"}
    for hit in reader.examine(channel, Context(0, RATE, seconds)):
        if hit.certainty == Certainty.DECODED:
            return (
                result
                | dict(hit.facts)
                | {"type": hit.type, "checked": "passed", "text": "\n".join(hit.content)}
            )
    return result


# Fixed program, no command, environment, files or module names from the request. Limit the
# address space before importing the numerical libraries. A timeout also covers interpreter start.
_LIMITS = """
import resource, sys, json
resource.setrlimit(resource.RLIMIT_CORE, (0,0))
resource.setrlimit(resource.RLIMIT_AS, (1024**3,1024**3))
resource.setrlimit(resource.RLIMIT_CPU, (6,6))
"""
_CHILD = """
from airsweeper.viewer.redecode import _read
print(json.dumps(_read(sys.stdin.buffer.read(), json.loads(sys.argv[1]))))
"""


async def decode(data: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    """Run a bounded, single-threaded reader. A crash is not a negative reading."""
    if data != await asyncio.to_thread(_example):
        raise Problem("not_example", "Only the generated paging example is allowed.", 403)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _LIMITS + _CHILD,
        json.dumps({k: v for k, v in spec.items() if k not in ("key", "recording", "clip")}),
        env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(child.communicate(data), 10)
        if child.returncode:
            raise Problem("decoder_failed", "The decoder stopped or reached its resource limit.")
        return json.loads(out)
    except TimeoutError as error:
        raise Problem("decoder_timeout", "The decoder ran out of time.") from error
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@jobs.handler(KIND, "slow")
async def step(conn: AsyncConnection, job: jobs.Job) -> bool:
    """Keep the result out of the public jobs feed. Cancel before publishing even mid-read."""
    settings = jobs.settings
    if settings is None or not enabled(settings):
        raise Problem("disabled", "Synthetic decoding is off.")
    # Each committed step releases the job lock so that a pending cancellation wins before
    # publication. The middle step may finish its bounded read, but its answer stays private.
    job.progress += 1
    if job.progress == 1:
        reader = await asyncio.to_thread(_reader, job.spec["decoder"])
        await conn.execute(
            "UPDATE viewer.clip_run SET version=%s WHERE job=%s", (reader.version, job.id)
        )
        return False
    if job.progress == 2:
        spec = job.spec
        where = Where(spec["recording"], spec["key"], clip=spec["clip"])
        db = Database(settings.read_dsn)
        await db.open()
        try:
            data = await samples(Signals(settings, db), where)
        finally:
            await db.close()
        answer = await decode(data, spec)
        saved = await conn.execute(
            "UPDATE viewer.clip_run SET answer=%s WHERE job=%s AND version=%s",
            (Jsonb(answer), job.id, answer["version"]),
        )
        if not saved.rowcount:
            raise Problem("reader_changed", "The decoder changed. Start a new reading.")
        return False
    return True

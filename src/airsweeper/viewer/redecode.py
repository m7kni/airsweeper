"""Read one authorised paging clip again, apart from the viewer and its worker."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import sys
from contextlib import suppress
from typing import Any

import numpy as np
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.decoder_programs import find
from airsweeper.viewer import jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.signal import Signals, Where
from airsweeper.viewer.settings import Settings

READERS = ("pocsag", "flex")
VERSION = 6  # clip reader version, independent of the sweep detectors
MAX_MS = 8000
MAX_RATE = 48_000
KIND = "clip_decode"


def enabled(settings: Settings) -> bool:
    if not settings.edit_dsn:
        return False
    if settings.allow_redecode is not None:
        return settings.allow_redecode
    return (os.environ.get("AIRSWEEPER_LISTEN") or settings.listen) in ("127.0.0.1", "::1")


async def available(signals: Signals, where: Where) -> tuple[dict[str, dict[str, int]], str]:
    """Apply the same item and whole-clip checks as a SigMF download."""
    found = await signals.clips(where)
    choices = {}
    for one in found["clips"]:
        rate = one["rate_hz"]
        if one["state"] != "available" or one["partly_silent"] or not 16_000 <= rate <= MAX_RATE:
            continue
        count = one["bytes"] // 4
        if 100 * rate <= count * 1000 <= MAX_MS * rate:
            choices[one["clip"]] = {
                "rate_hz": rate,
                "length_ms": count * 1000 // rate,
                "count": count,
                "first": one["first"],
                "centre_hz": one["centre_hz"],
            }
    why = next(
        (e["message"] for e in found["why"]),
        "Choose an available paging clip without silenced parts, 100 ms to 8 seconds at 16 to 48 kHz.",
    )
    return choices, why


async def select(signals: Signals, where: Where, asked: dict[str, Any]) -> dict[str, int]:
    choices, why = await available(signals, where)
    if where.clip not in choices:
        raise Problem("clip_refused", why, 403)
    shape = choices[where.clip]
    if asked["end_ms"] > shape["length_ms"]:
        raise Problem("bad_range", "The selected interval extends beyond the clip.")
    return shape


async def samples(signals: Signals, where: Where, shape: dict[str, int]) -> bytes:
    download = await signals.data(where)
    if download.size != 4 * shape["count"]:
        raise Problem("clip_changed", "The clip has changed.", 409)
    return b"".join([part async for part in download.body])


def _tuned(data: bytes, spec: dict[str, Any]) -> np.ndarray:
    iq = np.frombuffer(data, "<i2").astype(np.float32).view(np.complex64)
    rate = spec["rate_hz"]
    part = iq[spec["start_ms"] * rate // 1000 : spec["end_ms"] * rate // 1000]
    phase = -2j * np.pi * spec["offset_hz"] * np.arange(part.size) / rate
    return (part * np.exp(phase)).astype(np.complex64)


def listen(data: bytes, spec: dict[str, Any]) -> str:
    """A fresh, quiet, mono listen. Never publish this as the item's original sound."""
    iq = _tuned(data, spec)
    if spec["mode"] == "FM":
        audio = np.angle(iq[1:] * iq[:-1].conj()) / np.pi
    else:
        audio = np.abs(iq) / 32768
        audio -= audio.mean()
    return base64.b64encode((audio * 0.15).astype("<f4").tobytes()).decode("ascii")


def _all(data: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    """Fixed in-process detectors inside the limited child. Only public facts leave it."""
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.detectors.dsc import DscVhf
    from airsweeper.detectors.lj1200 import Tower
    from airsweeper.detectors.packet import PacketRadio
    from airsweeper.detectors.paging import Flex, Pocsag
    from airsweeper.model import Candidate, Certainty, Span
    from airsweeper.packet_spec import parse_packet_spec

    rate = spec["rate_hz"]
    iq = np.frombuffer(data, "<i2").astype(np.float32).view(np.complex64) / np.float32(32768)
    if spec["offset_hz"]:
        iq *= np.exp(-2j * np.pi * spec["offset_hz"] * np.arange(iq.size) / rate).astype("c8")
    if spec["mode"] == "inverted":
        iq = iq.conj()
    hits: list[dict[str, Any]] = []
    readers = []
    if spec.get("packet"):
        try:
            rule = parse_packet_spec(spec["packet"])
        except ValueError, RecursionError:
            return {"error": "bad_packet"}
        readers.append("packet")
        for start, offset, length in rule.bursts(iq, rate):
            hits.append(
                {
                    "reader": "packet",
                    "type": "2-fsk-length-u8",
                    "certainty": "measured",
                    "facts": {"sample": start, "offset_hz": offset, "length": length},
                }
            )
    seconds = iq.size / rate
    times = (Span(0, seconds),)
    source = Candidate(1, -6000, 6000, 0, 0, 0, 1, times)
    channel = Channel(source, rate, iq, times, 0)
    for reader in (
        Pocsag(normal_only=True),
        Flex(normal_only=True),
        DscVhf(),
        Tower(),
        PacketRadio(),
    ):
        readers.append(reader.name)
        for hit in reader.examine(channel, Context(0, rate, seconds)):
            if hit.certainty == Certainty.DECODED:
                hits.append(
                    {
                        "reader": reader.name,
                        "type": hit.type,
                        "certainty": "decoded",
                        "facts": dict(hit.facts),
                    }
                )
    return {"readers": readers, "hits": hits}


def _read(data: bytes, spec: dict[str, Any], flex_tool: str) -> dict[str, Any]:
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.detectors.paging import Flex, Pocsag
    from airsweeper.model import Candidate, Certainty, Span

    if spec.get("decoder") == "all":
        return _all(data, spec)
    reader = {"pocsag": Pocsag, "flex": Flex}[spec["decoder"]](normal_only=True)
    iq = _tuned(data, spec)
    if spec["mode"] == "inverted":
        iq = iq.conj()
    rate = spec["rate_hz"]
    seconds = len(iq) / rate
    times = (Span(0, seconds),)
    source = Candidate(1, -6000, 6000, 0, 0, 0, 1, times)
    channel = Channel(source, rate, iq, times, 0)
    result: dict[str, Any] = {"version": VERSION, "checked": "no match"}
    for hit in reader.examine(channel, Context(0, rate, seconds)):
        if hit.certainty == Certainty.DECODED:
            text = hit.content
            if reader.name == "flex" and hit.facts["carries"] == "paging":
                if not flex_tool:
                    return {"error": "decoder_missing"}
                from airsweeper.listen_paging import flex_clip_text

                text = flex_clip_text(iq, rate, flex_tool)
            return (
                result
                | dict(hit.facts)
                | {"type": hit.type, "checked": "passed", "text": "\n".join(text)}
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
print(json.dumps(_read(sys.stdin.buffer.read(), json.loads(sys.argv[1]), sys.argv[2])))
"""


async def decode(data: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    """Run a bounded, single-threaded reader. A crash is not a negative reading."""
    spec = {"rate_hz": 48_000, **spec}
    all_readers = spec.get("decoder") == "all"
    if (
        not 16_000 <= spec["rate_hz"] <= (256_000 if all_readers else MAX_RATE)
        or not 0 < len(data) <= 4 * min(524288, spec["rate_hz"] * MAX_MS // 1000)
        or len(data) % 4
    ):
        raise Problem("unsupported_clip", "Unsupported clip length or sample rate.")
    # The worker's executable search path is trusted configuration, not a request field.
    # Ignore relative entries, including the current directory.
    tool = None
    if spec.get("decoder") == "flex":
        path = os.pathsep.join(part for part in os.get_exec_path() if os.path.isabs(part))
        tool = find("multimon-ng", path=path)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _LIMITS + _CHILD,
        json.dumps(
            {
                k: v
                for k, v in spec.items()
                if k in ("decoder", "mode", "start_ms", "end_ms", "offset_hz", "rate_hz", "packet")
            }
        ),
        tool or "",
        env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(child.communicate(data), 10)
        if child.returncode:
            raise Problem("decoder_failed", "The decoder stopped or reached its resource limit.")
        answer = json.loads(out)
        if answer.get("error") == "bad_packet":
            raise Problem("bad_packet", "Check the packet format and its bounds.")
        if answer.get("error") == "decoder_missing":
            raise Problem(
                "decoder_missing", "Install multimon-ng with FLEX_NEXT to read FLEX text."
            )
        return answer
    except TimeoutError as error:
        raise Problem("decoder_timeout", "The decoder ran out of time.") from error
    finally:
        if child.returncode != 0:
            # A cancelled or failed Python reader must not leave its FLEX tool running.
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            await child.wait()


@jobs.handler(KIND, "slow")
async def step(conn: AsyncConnection, job: jobs.Job) -> bool:
    """Keep the result out of the public jobs feed. Cancel before publishing even mid-read."""
    settings = jobs.settings
    if settings is None or not enabled(settings):
        raise Problem("disabled", "Reading a clip again needs a local viewer with editing on.")
    # Each committed step releases the job lock so that a pending cancellation wins before
    # publication. The middle step may finish its bounded read, but its answer stays private.
    job.progress += 1
    if job.progress == 1:
        await conn.execute("UPDATE viewer.clip_run SET version=%s WHERE job=%s", (VERSION, job.id))
        return False
    if job.progress == 2:
        spec = job.spec
        where = Where(spec["recording"], spec["key"], clip=spec["clip"], message_types=READERS)
        db = Database(settings.read_dsn)
        await db.open()
        try:
            signals = Signals(settings, db)
            shape = await select(signals, where, spec)
            if not shape.items() <= spec.items():
                raise Problem("clip_changed", "The clip has changed.", 409)
            data = await samples(signals, where, shape)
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

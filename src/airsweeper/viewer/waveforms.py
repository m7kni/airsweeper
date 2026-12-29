"""Local inference over permitted narrow clips. Never send samples to a service."""

from __future__ import annotations

import asyncio
import subprocess
from uuid import UUID

import numpy as np
from numpy.typing import NDArray
from psycopg import AsyncConnection
from scipy.signal import resample

from airsweeper.viewer import jobs
from airsweeper.viewer import waveform_cache as cache
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media import signal
from airsweeper.viewer.settings import Settings
from airsweeper.viewer.signal_embedding import SAMPLE_RATE_HZ, SAMPLES


async def _source(conn: AsyncConnection, recording: UUID, key: str) -> signal._Place | None:
    try:
        return await signal._find(conn, signal.Where(recording.hex, key), first_complete=True)
    except Problem as exc:
        if exc.status == 404:
            return None
        raise


async def _cut(
    reader: signal.Signals, target: cache.Target
) -> tuple[str, NDArray[np.complex64]] | None:
    async with reader._db.read() as conn:
        place = await _source(conn, target.recording, target.key)
    if not place:
        return None
    one = next((c for c in place.clips if c.complete and c.set_id == target.set_id), None)
    if not one:
        return None
    asked, rate = place.asked, one.clip.rate_hz
    low, high = one.flat()
    if not low <= asked.freq_hz < high or not SAMPLE_RATE_HZ <= rate <= 10_000_000:
        return None
    first, stop = one.inside(asked.first, asked.stop)
    count = (SAMPLES * rate + SAMPLE_RATE_HZ - 1) // SAMPLE_RATE_HZ
    if stop - first < count:
        return None
    raw = await reader._raw(one, reader._heavy)

    def read(step: signal.Step) -> NDArray[np.complex64]:
        samples = np.concatenate(list(raw.samples(reader._folder, first, first + count, step)))
        signal._mix(samples, first, one.clip.centre_hz - asked.freq_hz, rate, step)
        if rate != SAMPLE_RATE_HZ:
            # Fixed-length Fourier resampling also bounds work for coprime source rates.
            samples = resample(samples, SAMPLES)
        return samples[:SAMPLES]

    cut = await reader._heavy.run(read)
    if cut.size != SAMPLES or not np.isfinite(cut).all() or not cut.any():
        return None
    return one.clip.sha256, cut


async def index(db: Database, settings: Settings) -> tuple[int, int]:
    """Count saved attempts and vectors. Stop if the entire batch was superseded."""
    model = settings.waveform
    if not model:
        return 0, 0
    reader = signal.Signals(settings, db)
    targets = await cache.pending(db, model.space)
    if not targets:
        return 0, 0
    cuts, hashes = [], {}
    for target in targets:
        try:
            found = await _cut(reader, target)
        except Problem:
            # A changing or inaccessible clip must not stall all the later rows.
            continue
        if found:
            digest, cut = found
            hashes[target] = digest
            cuts.append(cut)
    # A failed CPU process is an error, not a batch of missing matches.
    vectors = await asyncio.to_thread(model.batch, cuts) if cuts else []
    by_target = dict(zip(hashes, vectors, strict=True))
    saved = embedded = 0
    async with db.edit() as conn:
        for target in targets:
            vector = by_target.get(target)
            if await cache.store(
                conn, target, hashes.get(target), vector.tolist() if vector is not None else None
            ):
                saved += 1
                embedded += vector is not None
    return saved, embedded


async def rebuild(settings: Settings) -> str:
    """Catch up all pending clips for the configured model, without dropping prior work."""
    if not settings.waveform:
        raise ValueError(settings.waveform_error or "Set viewer.ml.waveform_directory first")
    db = Database(settings.read_dsn, settings.edit_dsn)
    await db.open()
    try:
        total = deferred = 0
        while True:
            tried, made = await index(db, settings)
            total += made
            deferred += tried - made
            if not tried:
                return f"{settings.waveform.space}: indexed {total}, deferred {deferred}"
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError(
            "Local waveform inference failed. Check the interpreter and model."
        ) from error
    finally:
        await db.close()


@jobs.every(30)
async def tick(db: Database) -> None:
    if jobs.settings and jobs.settings.waveform:
        await index(db, jobs.settings)


async def _allowed(conn: AsyncConnection, recording: UUID, key: str, digest: str) -> bool:
    place = await _source(conn, recording, key)
    return bool(place and any(c.complete and c.clip.sha256 == digest for c in place.clips))


async def similar(conn: AsyncConnection, recording: UUID, key: str, space: str) -> list[dict]:
    """Recheck current clip policy for the query and each result."""
    if not await cache.indexed(conn, [(recording, key)], space):
        raise Problem("no_waveform", "No usable waveform for this burst.", 404)
    rows = await cache.neighbours(conn, recording, key, space)
    if not rows:
        return []
    if not await _allowed(conn, recording, key, rows[0].source_hash):
        raise Problem("no_waveform", "No usable waveform for this burst.", 404)
    matches = []
    for candidate in rows:
        if await _allowed(conn, candidate.recording, candidate.key, candidate.clip_hash):
            matches.append(
                {
                    "recording": candidate.recording.hex,
                    "key": candidate.key,
                    "freq_hz": candidate.freq_hz,
                    "t": candidate.t.isoformat(),
                }
            )
            if len(matches) == 5:
                break
    return matches

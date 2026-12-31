"""Local tuner agent. A device can only be opened by explicit configuration and opt-in."""

from __future__ import annotations

import argparse
import json
import os
import select
import sys
from base64 import b64encode
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from airsweeper.config import Radio, check_sdrplay_gain, is_sdrplay

if TYPE_CHECKING:
    from airsweeper.agent_pool import Pool
    from airsweeper.roving import Watchlist
    from airsweeper.sources.recording_session import RecordingSession
    from airsweeper.sources.session import SessionConfig, SourceSession


def _say(**fields: object) -> None:
    sys.stdout.write(json.dumps(fields) + "\n")
    sys.stdout.flush()


def _agent_radio(radio: Radio) -> Radio:
    """An agent has no sweep gain search. Select stages before opening the stream."""
    check_sdrplay_gain(radio, radio.gain)
    if not is_sdrplay(radio):
        return radio
    defaults = {"rfgr": 0.0} if radio.agc else {"rfgr": 0.0, "ifgr": 40.0}
    return replace(radio, gains=radio.gains or defaults, bias_t=False)


def _watchlist(path: Path, pool: Pool) -> Watchlist:
    from airsweeper.roving import load_watchlist

    plan = load_watchlist(path)
    for tuner in plan.tuner:
        radio = pool.known.get(tuner.label)
        if radio is None or tuner.label == pool.pinned:
            continue
        check_sdrplay_gain(radio, tuner.gain)
        for watch in plan.watch:
            if watch.allows(tuner):
                check_sdrplay_gain(radio, watch.gain)
    return plan


def _roam(
    args: argparse.Namespace, folder: Path, pool: Pool | None, plan: Watchlist | None
) -> None:
    from airsweeper.roving import run_watchlist, sweep

    if pool is None:
        results = run_watchlist(args.roving, folder, args.carrier_hz)
    else:
        assert plan is not None
        results = sweep(
            plan.watch,
            lambda: pool.tuners(plan.tuner),
            pool.start,
            folder,
            synthetic=lambda t: pool.known[t.label].driver == "synthetic",
            workers=max(1, min(16, len(plan.tuner))),
        )
    for tuner, meta in results:
        _say(radio=tuner.label, file=meta.file)


def _pin(
    args: argparse.Namespace,
    folder: Path,
    config: SessionConfig,
    receiver: SourceSession,
    radio: Radio | None,
) -> None:
    from airsweeper.pinned import Monitor, Pinned
    from airsweeper.sources.recording_session import RecordingSession

    def publish(row: Monitor) -> None:
        _say(db=row.db, pcm=[b64encode(block).decode("ascii") for block in row.pcm])

    a, b, record = args.pinned
    pinned = Pinned(
        receiver, config, (a, b, record), publish, limit=args.chunks, real_adc=args.packed_real
    )
    clip = RecordingSession(
        pinned,
        pinned.config,
        epoch=datetime.now(UTC),
        synthetic=radio is None or radio.driver == "synthetic",
        label=radio.label if radio else "",
        pre_trigger_s=0,
    )
    try:
        clip.start_recording(folder)
        saved = 0
        while pinned.wanted is None or saved < pinned.wanted:
            saved += next(clip).iq.size
        meta = clip.stop_recording()
        _say(file=meta.file if meta else None, samples=saved)
    finally:
        clip.stop()


def _commands(continuous: bool) -> Iterator[str | None]:
    if not continuous:
        yield from sys.stdin
        return
    # A quiet control pipe must not stop the sample clock. Read raw bytes so
    # select cannot miss a command already buffered in a TextIOWrapper.
    pending = b""
    while True:
        if not select.select([sys.stdin], [], [], 0)[0]:
            yield None
            continue
        block = os.read(sys.stdin.fileno(), 4096)
        if not block:
            if pending:
                yield pending.decode()
            return
        *lines, pending = (pending + block).split(b"\n")
        if len(pending) > 4096:
            raise ValueError("agent control line too long")
        for line in lines:
            yield line.decode()


def _control(stream: RecordingSession, folder: Path, radio: Radio | None) -> None:
    end = 0
    for line in _commands(radio is not None):
        if line is None:
            chunk = next(stream)
            end = chunk.first + chunk.iq.size
            continue
        answer: dict[str, object] = {}
        match line.split():
            case ["read", count]:
                chunks = int(count)
                if chunks < 1:
                    raise ValueError("read needs a positive chunk count")
                for _ in range(chunks):
                    chunk = next(stream)
                    end = chunk.first + chunk.iq.size
            case ["gain", gain]:
                value = float(gain)
                if radio is not None:
                    check_sdrplay_gain(radio, value)
                stream.set_gain(value)
            case ["tune", centre]:
                stream.retune(int(centre))
            case ["record"]:
                stream.start_recording(folder)
            case ["stop"]:
                meta = stream.stop_recording()
                answer["file"] = meta.file if meta else None
            case ["quit"]:
                break
            case _:
                raise ValueError("expected read N, gain DB, tune HZ, record, stop or quit")
        _say(end=end, **answer)


def run(args: argparse.Namespace, folder: Path, radios: Sequence[Radio] = ()) -> None:
    """Claim the pinned receiver first. Its label cannot also take sweep work."""
    from airsweeper.agent_pool import Claimed, Pool
    from airsweeper.sources.recording_session import (
        DEFAULT_MAX_BYTES,
        DEFAULT_PRE_TRIGGER_S,
        RecordingSession,
    )
    from airsweeper.sources.session import SessionConfig
    from airsweeper.sources.synthetic import Synthetic
    from airsweeper.sources.synthetic_session import SyntheticStream

    if args.configured and args.gain is not None:
        for candidate in radios:
            if not args.radio or candidate.label == args.radio:
                check_sdrplay_gain(candidate, args.gain)
    if args.control_dsn_file is not None or args.slot is not None or args.spool is not None:
        if not args.control_dsn_file or not args.slot or args.slot < 1:
            raise ValueError("viewer control needs --control-dsn-file and a positive --slot")
        if args.configured and (not args.radio or args.spool):
            raise ValueError("configured viewer control needs --radio LABEL and forbids --spool")
        if (
            args.pinned
            or args.roving
            or (args.synthetic and args.radio)
            or args.discover
            or args.packed_real
            or args.rate_hz is not None
            or args.gain is not None
            or args.history_bytes is not None
            or args.pre_trigger_s is not None
            or (args.synthetic and args.centre_hz != 100_000_000)
            or args.carrier_hz != 100_001_000
            or args.chunks != 32
        ):
            raise ValueError("viewer control uses its own tuning and recording settings")
        try:
            from airsweeper.control_agent import serve
        except ModuleNotFoundError as error:
            raise ValueError("viewer control needs the search extra") from error
        selected = Pool(radios, args.radio).known[args.radio] if args.configured else None
        serve(args.control_dsn_file, args.slot, args.spool, radio=selected, centre=args.centre_hz)
        return
    if args.packed_real and (not args.pinned or not args.synthetic):
        raise ValueError("--packed-real requires --synthetic and --pinned")
    if args.synthetic and (args.radio or args.discover):
        raise ValueError("--radio and --discover require --configured")
    pool = Pool([_agent_radio(r) for r in radios], args.radio or "") if args.configured else None
    if pool and args.discover:
        if args.pinned or args.roving or args.radio:
            raise ValueError("--discover cannot be combined with a tuning")
        for item in pool.inventory():
            _say(**item)
        return
    plan = _watchlist(args.roving, pool) if pool and args.roving else None
    folder.mkdir(parents=True, exist_ok=True)
    if args.roving and not args.pinned:
        if args.radio:
            raise ValueError("set roving labels in the watchlist")
        _roam(args, folder, pool, plan)
        return
    if pool and not args.radio:
        raise ValueError("--configured needs --radio LABEL for this operation")
    radio = pool.known[args.radio] if pool else None
    rate = (
        args.rate_hz if args.rate_hz is not None else (radio.rate_hz if radio else 0) or 2_400_000
    )
    # As in the recorder, staged settings replace the scalar session request.
    # Claimed reads back the applied gain for pinned and recorded chunks.
    gain = (
        args.gain
        if args.gain is not None
        else (radio.gain if radio and not isinstance(radio.gain, str) else 0)
    )
    config = SessionConfig(args.centre_hz, rate, gain)
    if args.pinned and (args.chunks < 1 or rate < 32_000 or rate > 50_000_000 or rate % 1000):
        raise ValueError("need positive chunks and a pinned rate from 32 to 50000 kS/s")
    receiver: SourceSession
    if radio:
        receiver = Claimed(radio, config)
    else:
        source = SyntheticStream(args.carrier_hz)
        tuning = config
        if args.packed_real:
            if 2 * abs(args.carrier_hz - config.centre_hz) >= config.rate_hz:
                raise ValueError("carrier outside the ADC band")
            source = SyntheticStream(args.carrier_hz, 2 * source.chunk_samples)
            tuning = SessionConfig(
                config.centre_hz - config.rate_hz // 2, 2 * config.rate_hz, config.gain
            )
        receiver = Synthetic(source).start(tuning)
    try:
        if args.pinned:
            if isinstance(receiver, Claimed) and any(
                2 * abs(hz - config.centre_hz) + 12500 > receiver.usable for hz in args.pinned
            ):
                raise ValueError("pinned channel outside usable bandwidth")
            if args.roving:
                with ThreadPoolExecutor(1) as workers:
                    sweep = workers.submit(_roam, args, folder, pool, plan)
                    _pin(args, folder, config, receiver, radio)
                    sweep.result()
            else:
                _pin(args, folder, config, receiver, radio)
            return
        history = radio.pre_trigger_s if radio else DEFAULT_PRE_TRIGGER_S
        limit = radio.history_bytes if radio else DEFAULT_MAX_BYTES
        stream = RecordingSession(
            receiver,
            config,
            epoch=datetime.now(UTC),
            synthetic=radio is None or radio.driver == "synthetic",
            label=radio.label if radio else "",
            pre_trigger_s=history if args.pre_trigger_s is None else args.pre_trigger_s,
            max_bytes=limit if args.history_bytes is None else args.history_bytes,
        )
        try:
            _control(stream, folder, radio)
        finally:
            stream.stop()
    finally:
        receiver.stop()

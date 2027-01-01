"""Read clear calls from a search replica and publish automatic readings locally."""

import argparse
import asyncio
import json
import os
import secrets
import struct
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg

from airsweeper import config, diagnostics, listen_automatic, listen_transcribe, telemetry
from airsweeper.listen import decoder
from airsweeper.listen import transcript_queue as queue
from airsweeper.listen.speech_backend import TEXT_REJECTED, Retries, SpeechBackend
from airsweeper.listen.speech_windows import joined, plan, validate_vad
from airsweeper.listen_cohere import MODELS
from airsweeper.viewer import db, files, settings
from airsweeper.viewer.errors import Problem

VERSIONS = {"openvino": "openvino-int8-1", "nvidia": "cohere-bf16-1"}


class WorkerError(RuntimeError):
    """Only fixed diagnostics safe to show without exposing model or database output."""


class RejectedText(Exception):
    """A complete reply carried a deterministic text rejection."""


class InvalidReading(Exception):
    """The worker reported a retryable failure and is still in sync."""


def _root(value):
    prefix, _, folder = value.partition("=")
    if not Path(prefix).is_absolute() or not Path(folder).is_absolute():
        raise argparse.ArgumentTypeError("expected /stored/prefix=/mounted/folder")
    return config.FileRoot(prefix, folder)


def _options(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", required=True)
    parser.add_argument("--backend", choices=VERSIONS, default="openvino")
    parser.add_argument("--root", type=_root, action="append", default=[])
    parser.add_argument("--models", type=Path)
    parser.add_argument("--ten-vad")
    parser.add_argument("--model", choices=MODELS, default=MODELS[0])
    parser.add_argument("--word-timestamps", action="store_true")
    parser.add_argument("--python", type=Path)
    parser.add_argument("--timeout", type=int, default=180, help="maximum seconds per call")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--watch",
        type=int,
        nargs="?",
        const=300,
        metavar="SECONDS",
        help="check again when idle (default every 300 seconds)",
    )
    mode.add_argument("--check", type=int, metavar="N", help="compare N saved readings read-only")
    mode.add_argument("--status", action="store_true", help="count distinct transmissions only")
    args = parser.parse_args(argv)
    if len(args.root) > 2 or (not args.status and not (args.python and args.models and args.root)):
        parser.error("give --python, --models and one or two --root mappings")
    if args.timeout < 1 or (args.watch is not None and args.watch < 1):
        parser.error("use positive seconds")
    if args.check is not None and not 1 <= args.check <= 200:
        parser.error("check 1 to 200 calls")
    validate_vad(args.ten_vad)
    return args


@asynccontextmanager
async def _worker(args, model):
    # One model owns the device until the end of its batch. Never give it a login or a path to audio.
    command = [
        str(args.python if args.python.parent == Path(".") else args.python.absolute()),
        "-I",
        "-u",
        str(Path(__file__).with_name("openvino_speech.py")),
        *(["--nvidia"] if args.backend == "nvidia" else []),
        model,
        str(args.models.absolute()),
        *(["--word-timestamps"] if args.word_timestamps and model in MODELS else []),
    ]
    # Budget for startup and up to 200 calls. Model and GPU mappings need more
    # virtual address space than a single short-lived packet decoder.
    with TemporaryDirectory() as work:
        env = diagnostics.decoder_env(
            HOME=work,
            HF_HUB_OFFLINE="1",
            TOKENIZERS_PARALLELISM="false",
            OTEL_SDK_DISABLED="true",
        )
        # An explicitly empty selector hides all cards, unlike an unset one.
        if args.backend == "nvidia" and "CUDA_VISIBLE_DEVICES" in os.environ:
            env["CUDA_VISIBLE_DEVICES"] = os.environ["CUDA_VISIBLE_DEVICES"]
        child = await asyncio.create_subprocess_exec(
            *decoder.launcher(
                command,
                300 + _Replica.batch_size * args.timeout,
                memory_gib=1024 if args.backend == "nvidia" else 64,
            ),
            start_new_session=True,
            cwd=work,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            limit=4 << 20,
            env=env,
        )
        try:
            async with asyncio.timeout(300):
                line = await child.stdout.readline() if child.stdout else b""
                ready = json.loads(line) if line.endswith(b"\n") else None
                if ready == {"failure": "memory"}:
                    raise WorkerError("Not enough NVIDIA card memory")
                if ready == {"failure": "card"}:
                    raise WorkerError("Expected one visible NVIDIA card with BF16 support")
                if ready != {"ready": True}:
                    raise WorkerError(
                        "Speech model unavailable. Check the card, runtime and weights"
                    )
            yield child
        finally:
            # A helper may still hold the pipes after the leader has exited.
            decoder.stop_group(child.pid)
            await child.communicate()
            telemetry.update(gpu_memory=0)


async def _read(child, store, job, args):
    audio = await store.audio(job.key, job.recording)
    try:
        samples = await asyncio.to_thread(listen_transcribe._pcm, bytes(audio.data), 16000)
    finally:
        audio.space.free()
    samples = samples.astype("<f4")
    bounds = await asyncio.to_thread(plan, samples, args.ten_vad)
    readings = [await _piece(child, samples[a:b]) for a, b in bounds]
    text, segments = joined(bounds, readings, words=args.word_timestamps and job.model in MODELS)
    _validate_reading(text, segments)
    return text or None, segments, len(samples) / 16000


def _validate_reading(text, segments, seconds=None):
    # Validate the reply's structure before treating any supplied text as a rejection.
    listen_automatic._result(None, segments, "en")
    if seconds is not None and any(part["end"] > seconds + 0.01 for part in segments):
        raise ValueError
    if listen_transcribe._hallucination(text):
        raise RejectedText


async def _piece(child, samples):
    payload = samples.tobytes()
    assert child.stdin and child.stdout
    child.stdin.write(struct.pack("<I", len(payload)))
    child.stdin.write(payload)
    await child.stdin.drain()
    line = await child.stdout.readline()
    if not line.endswith(b"\n"):
        raise ValueError  # EOF may have left part of a reply, even valid JSON.
    answer = json.loads(line)
    if not isinstance(answer, dict):
        raise TypeError
    if "failure" in answer:
        if answer == {"failure": "memory"}:
            raise WorkerError("Not enough NVIDIA card memory")
        if answer == {"failure": "device"}:
            raise WorkerError("NVIDIA inference stopped. Check the card and runtime")
        if answer == {"failure": TEXT_REJECTED}:
            raise RejectedText
        if answer == {"failure": "invalid_response"}:
            raise InvalidReading
        raise ValueError
    text, segments = answer["text"], answer["segments"]
    if not isinstance(text, str) or not isinstance(segments, list):
        raise TypeError
    if (memory := answer.get("gpu_mib")) is not None:
        if type(memory) not in (int, float) or not memory >= 0:
            raise ValueError
        telemetry.update(gpu_memory=int(memory * 1048576))
    _validate_reading(text, segments, len(samples) / 16000)
    return text, segments


def _compare(report, reference, text):
    original = listen_transcribe._words(reference or "")
    words = listen_transcribe._words(text or "")
    prev = list(range(len(words) + 1))
    for i, word in enumerate(original, 1):
        row = [i]
        for j, other in enumerate(words, 1):
            row.append(min(row[-1] + 1, prev[j] + 1, prev[j - 1] + (word != other)))
        prev = row
    report.update(compared=1, words=len(original), edits=prev[-1], identical=int(prev[-1] == 0))


def _counts(pg, general, *, totals=False):
    done, waiting, failed = queue.count(pg, general)
    if totals:
        telemetry.update(calls_done=done, calls_waiting=waiting, calls_failed=failed)
    print(json.dumps({"done": done, "waiting": waiting, "failed": failed}), flush=True)
    return waiting


type _Responses = AsyncGenerator[tuple[queue.Job, tuple[str | None, list, str | None]]]


@dataclass(frozen=True)
class _Replica:
    pg: psycopg.Connection
    args: argparse.Namespace
    store: files.Files
    model: str
    batch_size = 200

    def read(self, rows, lock):
        return _read_batch(self.pg, self.args, self.store, self.model, list(reversed(rows)))


async def _read_batch(pg, args, store, model, jobs):
    # A timed-out response must never be consumed for the next call.
    while jobs:
        async with _worker(args, model) as child:
            while jobs:
                job = jobs.pop()
                # Keep the model warm but reserve only the next call. The yield
                # includes the caller's save, on the very same session.
                lease = nullcontext(True) if args.check else queue.claim(pg, job, args.timeout + 30)
                with lease as owned:
                    if not owned:
                        continue
                    result, restart = await _attempt(child, store, job, args)
                    yield job, result
                    if restart:
                        break


async def _attempt(child, store, job, args):
    started = time.monotonic()
    trace = telemetry.start(kind="worker")
    trace.phase("decode")
    failure = None
    restart = False
    text, segments = None, []
    try:
        async with asyncio.timeout(args.timeout):
            text, segments, seconds = await _read(child, store, job, args)
        telemetry.update(speed=seconds / max(time.monotonic() - started, 0.001))
    except RejectedText:
        failure = TEXT_REJECTED
    except InvalidReading:
        # Older replies do not say whether the model's output was deterministic.
        failure = "invalid_response"
    except TimeoutError, subprocess.TimeoutExpired:
        failure, restart = "timeout", True
    except Problem as error:
        if error.status >= 500:
            raise
        failure = "missing_audio" if error.status == 404 else "invalid_audio"
    except subprocess.CalledProcessError, listen_transcribe.EmptyAudio:
        failure = "invalid_audio"
    except ValueError, KeyError, TypeError, OverflowError, ConnectionError:
        failure, restart = "invalid_response", True
    finally:
        trace.finish(error=RuntimeError() if failure else None)
    return (text, segments, failure), restart


def _key(job):
    return job.model, job.event, job.mp3


@dataclass
class _Progress:
    retries: Retries[tuple[str, int, str]]
    done: int = 0


async def _wait_for_lock():
    print("Transcription queue locked; retrying shortly", file=sys.stderr, flush=True)
    await asyncio.sleep(0.5 + secrets.randbelow(500) / 1000)


async def _save(pg, job, version, text, segments, failure, *, backend="openvino"):
    # Stay inside the session claim. Each save opens a fresh transaction and
    # rechecks the job, so a rolled-back insert never costs another inference.
    while True:
        try:
            return queue.save(pg, job, version, text, segments, failure, backend=backend)
        except psycopg.errors.LockNotAvailable:
            await _wait_for_lock()


async def _batch(pg, backend: SpeechBackend[queue.Job, _Responses], jobs, report, args, progress):
    for job in jobs:
        if job.reuse:
            with queue.claim(pg, job, 30) as owned:
                if owned and await _save(pg, job, "", None, [], None):
                    report["copies"] += 1
    refresh = time.monotonic() + 60
    async with aclosing(backend.read([job for job in jobs if not job.reuse], None)) as results:
        async for job, (text, segments, failure) in results:
            if failure:
                report["failures"] += 1
                # Never turn an arbitrary backend diagnostic into a public field.
                if args.check and failure in (
                    "missing_audio",
                    "invalid_audio",
                    "invalid_response",
                    TEXT_REJECTED,
                    "timeout",
                ):
                    report[failure] += 1
            if not args.check:
                if await _save(
                    pg, job, VERSIONS[args.backend], text, segments, failure, backend=args.backend
                ):
                    if failure:
                        progress.retries.record(_key(job), failure, job.attempts + 1)
                    else:
                        report["done"] += 1
                        progress.done += 1
                        telemetry.update(calls_done=progress.done)
            elif not failure:
                _compare(report, job.reference, text)
            if time.monotonic() >= refresh:
                _counts(pg, args.model)
                refresh = time.monotonic() + 60


async def _run(pg, store, args, progress):
    # Earlier workers take the exclusive form for the whole command.
    if not pg.execute("SELECT pg_try_advisory_lock_shared(119323303)").fetchone()[0]:
        raise WorkerError("Stop the older transcription worker before sharing the queue")
    if not args.check:
        queue.register(pg, VERSIONS[args.backend], args.model, args.backend)
    retries = progress.retries
    models = (args.model, "atc-whisper") if args.backend == "openvino" else (args.model,)
    backends = [_Replica(pg, args, store, model) for model in models]
    while True:
        waiting = _counts(pg, args.model)
        if not waiting and not args.check:
            if not args.watch:
                return
            telemetry.update(speed=0)
            await asyncio.sleep(args.watch)
            continue
        retries.expire()
        batches = []
        for backend in backends:
            # Look past every delayed job so a full batch of failures cannot starve new calls.
            limit = args.check or backend.batch_size
            jobs = queue.pending(
                pg,
                backend.model,
                limit + len(retries.deadlines),
                check=bool(args.check),
                version=VERSIONS[args.backend],
            )
            batches.append(
                [j for j in jobs if j.reuse or not j.attempts or _key(j) not in retries.deadlines][
                    :limit
                ]
            )
        if args.check:
            # Alternate models while choosing the sample. Run them serially on the card.
            chosen = [job for pair in zip_longest(*batches) for job in pair if job][: args.check]
            batches = [[j for j in chosen if j.model == m] for m in models]
        scheduled = list(zip(backends, batches, strict=True))
        if not args.check and len(backends) > 1:
            # On Intel both models share a card. Read fresh calls for both before
            # using the rest of this batch on the historical backlog.
            scheduled = [
                (backend, [job for job in jobs if job.historical == historical])
                for historical in (False, True)
                for backend, jobs in scheduled
            ]
        reports = {}
        for backend, jobs in scheduled:
            if jobs:
                report = reports.setdefault(backend.model, Counter())
                await _batch(pg, backend, jobs, report, args, progress)
        if args.check:
            print(json.dumps(reports), flush=True)
            if sum(r["compared"] for r in reports.values()) != args.check:
                raise RuntimeError("incomplete comparison")
            return
        if not any(reports.values()):
            if not args.watch:
                return
            telemetry.update(speed=0)
            delay = args.watch
            if retries.deadlines:
                delay = min(delay, max(0, min(retries.deadlines.values()) - time.monotonic()))
            await asyncio.sleep(delay)


async def _command(args):
    cfg = settings.resolve(
        config.Viewer(read_dsn_file=args.dsn_file, roots=config.FileRoots(*args.root)), Path.cwd()
    )
    progress = _Progress(Retries(bool(args.watch)))
    if not args.status and not args.check:
        telemetry.update(calls_done=0, speed=0, gpu_memory=0)
    while True:
        try:
            return await _session(cfg, args, progress)
        except psycopg.errors.LockNotAvailable:
            if args.status or args.check:
                raise
            # Outside a save, discard any partial session locks and stale batch.
            # The connection and transaction contexts have already unwound.
            await _wait_for_lock()


async def _session(cfg, args, progress):
    with psycopg.connect(cfg.read_dsn, autocommit=True, connect_timeout=5) as pg:
        if args.status or args.check:
            pg.execute("SET default_transaction_read_only=on")
        pg.execute("SET search_path=radio,public")
        pg.execute("SET jit=off")
        pg.execute("SET max_parallel_workers_per_gather=0")
        pg.execute("SET statement_timeout='15s'")
        pg.execute("SET lock_timeout='1s'")
        pg.execute("SET idle_in_transaction_session_timeout='30s'")
        if args.status:
            _counts(pg, args.model, totals=True)
            return
        pool = db.Database(cfg.read_dsn)
        store = files.Files(cfg, pool)
        await pool.open()
        try:
            await _run(pg, store, args, progress)
        finally:
            await store.close()
            await pool.close()


def profile(
    watch,
    *,
    backend,
    dsn_file,
    root,
    python,
    models,
    timeout=180,
    ten_vad=None,
    model=MODELS[0],
    word_timestamps=False,
):
    """Use the same validated replica options from listen transcribe."""
    if (
        backend not in VERSIONS
        or model not in MODELS
        or type(word_timestamps) is not bool
        or not isinstance(root, list)
        or not 1 <= len(root) <= 2
        or not all(isinstance(v, str) and v.strip() for v in (dsn_file, python, models, *root))
        or type(timeout) is not int
        or timeout < 1
    ):
        raise ValueError
    options = [
        f"--dsn-file={dsn_file}",
        f"--backend={backend}",
        f"--python={python}",
        f"--models={models}",
        f"--model={model}",
        *(["--word-timestamps"] if word_timestamps else []),
        f"--timeout={timeout}",
        *[f"--root={item}" for item in root],
    ]
    if ten_vad is not None:
        validate_vad(ten_vad)
        options.append(f"--ten-vad={ten_vad}")
    if watch:
        options.append("--watch")
    _execute(_options(options))


def _execute(args):
    role = "queue" if args.status else "check" if args.check else args.backend
    telemetry.init("radio-transcribe", instance=role, source=__file__)
    try:
        asyncio.run(_command(args))
    except WorkerError:
        raise
    except Exception as error:  # noqa: BLE001 - database and model errors can contain private data
        raise RuntimeError("Transcription stopped: " + type(error).__name__) from None


def main(argv=None):
    try:
        _execute(_options(argv))
    except RuntimeError as error:
        sys.exit(str(error))
    finally:
        telemetry.shutdown()


if __name__ == "__main__":
    main()

"""Durable decoder batches. Replay the bank to rebuild histories and unfinished calls."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary

from .progress import write

_current: ContextVar[tuple[sqlite3.Connection, Path, Lock] | None] = ContextVar(
    "checkpoint", default=None
)
_writer_locks: WeakValueDictionary[Path, Lock] = WeakValueDictionary()
_writer_locks_guard = Lock()


def path(work):
    root = work.folder / ".unfinished"
    if pin := os.environ.get("AIRSWEEPER_HARVEST_PIN"):
        root = root / hashlib.sha256(pin.encode()).hexdigest()
    return root / hashlib.sha256(os.fsencode(work.path)).hexdigest()


def discard(work):
    if work.checkpoint and not work.saved and path(work).is_dir():
        shutil.rmtree(path(work))


def _writer_lock(root: Path) -> Lock:
    # Separate staging contexts share a lock only while their journal is in use.
    journal = (root / "windows.db").resolve()
    with _writer_locks_guard:
        return _writer_locks.setdefault(journal, Lock())


def _connect(root: Path) -> sqlite3.Connection:
    # Let SQLite wait for writers outside this process's lock.
    return sqlite3.connect(root / "windows.db", timeout=60)


@contextmanager
def staging(work, *, groups=()):
    if not work.checkpoint or work.saved:
        with tempfile.TemporaryDirectory(dir=work.folder) as folder:
            yield Path(folder)
        return
    from .decode import build

    root = path(work)
    base = work.folder / ".unfinished"
    base.mkdir(mode=0o700, exist_ok=True)
    if base.is_symlink():
        raise ValueError("unexpected checkpoint link")
    root.parent.mkdir(mode=0o700, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("unexpected checkpoint link")
    key = hashlib.sha256(
        repr(
            (
                work.stamp,
                work.meta,
                work.requests,
                work.gated,
                work.audit,
                work.retain,
                work.protected,
                work.cache_types,
                work.cache_limit,
                [(r.decoder, build(r.decoder)) for r in work.requests],
            )
        ).encode()
    ).hexdigest()
    if len(groups) > 1:
        from . import satellite, store

        # Whole-pass hits skip the window hashes, so pin the actual source,
        # reader policy, pass layout and any external satellite selection too.
        spec = (
            key,
            store.input_stamp(work.input_path, work.meta),
            work.gate_sensors,
            groups,
            satellite.routes(work),
        )
        key = hashlib.sha256(repr(spec).encode()).hexdigest()
    config = root / "settings.json"
    if config.exists():
        if json.loads(config.read_bytes()) != {"key": key}:
            raise ValueError("recording, settings or readers changed since interruption")
    else:
        write(config, {"key": key})
    writer = _writer_lock(root)
    with closing(_connect(root)) as db:
        with writer:
            db.execute("pragma journal_mode=wal")
            db.execute(
                "create table if not exists batches(key text primary key, result text) without rowid"
            )
            if len(groups) > 1:
                db.execute(
                    "create table if not exists passes(id integer primary key, seconds real, digest text, source text)"
                )
                db.execute(
                    "create table if not exists results(part integer, request integer, minute integer, data text, media text)"
                )
        current = _current.set((db, root, writer))
        try:
            yield root
        finally:
            _current.reset(current)


def plain_name(name):
    """Accept only a single plain filename from a private pass row."""
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\0" in name
    ):
        raise ValueError("invalid pass media")
    return name


def _regular(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError("invalid pass media") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid pass media")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def _files(row, root):
    from .events import picture_file

    for kind, item in row.output:
        if not isinstance(item, dict):
            raise TypeError("invalid pass media")
        if item.get("file"):
            name = plain_name(item["file"])
            if kind == "calls":
                yield root / "audio" / name
        decoded = item.get("decoded")
        if decoded is not None:
            if not isinstance(decoded, dict):
                raise TypeError("invalid pass media")
            if decoded.get("file"):
                plain_name(decoded["file"])
        if name := picture_file(kind, item):
            yield root / "audio" / plain_name(name)
    for cut in row.cuts:
        if not isinstance(cut, dict):
            raise TypeError("invalid pass media")
        name = plain_name(cut.get("name"))
        if cut.get("sigmf"):
            for suffix in (".sigmf-meta", ".sigmf-data.zst"):
                yield root / "intervals" / (name + suffix)


def save_pass(part, work, rows, seconds, digest, source_digest=None, *, neighbours=None):
    """Commit a whole bank atomically, one minute at a time. Zero is the joined result."""
    current = _current.get()
    if current is None:
        return
    db, root, writer = current
    indices = {request: index for index, request in enumerate(work.requests)}
    with writer, db:
        if not part:
            # The joined result replaces all provisional passes in one transaction.
            db.execute("delete from results")
            db.execute("delete from passes")
            db.execute("delete from batches where key glob 'trace:*'")
        elif neighbours is not None:
            # Window keys are hex or shared:hex. Keep reduced traces as private
            # binary batches in the same transaction as their pass receipt.
            tunes = {r.tuning: i for r, i in indices.items()}
            for (tune, first), trace in neighbours.traces.items():
                if tune in tunes:
                    key = f"trace:{part}:{tunes[tune]}:{first}:{hashlib.sha256(trace).hexdigest()}"
                    db.execute("insert into batches values(?,?)", (key, memoryview(trace)))
        for (request, minute), row in rows.items():
            media = []
            for file in _files(row, root if part else work.folder):
                with _regular(file) as source:
                    os.fsync(source.fileno())
                    media.append(hashlib.file_digest(source, "sha256").hexdigest())
            db.execute(
                "insert into results values(?,?,?,?,?)",
                (
                    part,
                    indices[request],
                    minute,
                    json.dumps(vars(row), allow_nan=False),
                    json.dumps(media),
                ),
            )
        db.execute("insert into passes values(?,?,?,?)", (part, seconds, digest, source_digest))


def restore(data):
    """Restore the types lost in the private JSON representation."""
    from airsweeper.model import Certainty

    from .decode import Result

    row = Result(**json.loads(data))
    row.certainty = Certainty(row.certainty)
    row.rejections = Counter(row.rejections)
    row.output = [(kind, item) for kind, item in row.output]
    row.restrictions = [(start, stop) for start, stop in row.restrictions]
    row.attempts = [(a, b, c, state) for a, b, c, state in row.attempts]
    return row


def completed_parts():
    current = _current.get()
    if current is None:
        raise ValueError("missing private journal")
    db, _, _ = current
    return [part for (part,) in db.execute("select id from passes")]


def load_pass(part, work, *, neighbours=None):
    """Restore private results only inside the matching recording's staging context."""
    current = _current.get()
    if current is None:
        return None
    db, root, _ = current
    saved = db.execute("select seconds,digest,source from passes where id=?", (part,)).fetchone()
    if not saved:
        return None
    rows = {}
    for index, minute, data, media in db.execute(
        "select request,minute,data,media from results where part=? order by rowid", (part,)
    ):
        row = restore(data)
        for file, expected in zip(
            _files(row, root if part else work.folder), json.loads(media), strict=True
        ):
            if not valid(file, expected):
                raise ValueError("missing or damaged pass media")
        rows[work.requests[index], minute] = row
    required = {r for r in work.requests if r.decoder != "widechirp"}
    if required != {req for req, _ in rows}:
        raise ValueError("incomplete channel pass checkpoint")
    if part and neighbours is not None:
        import numpy as np

        for key, data in db.execute(
            "select key,result from batches where key glob ?", (f"trace:{part}:*",)
        ):
            _, _, request, first, digest = key.split(":")
            tune = work.requests[int(request)].tuning
            if (
                tune not in neighbours.needed
                or len(data) > neighbours.remaining
                or hashlib.sha256(data).hexdigest() != digest
            ):
                raise ValueError("invalid neighbour trace")
            neighbours.traces[tune, int(first)] = np.frombuffer(data, dtype=np.int8)
            neighbours.remaining -= len(data)
    return rows, {}, *saved


def submit(pool, run, *args, **kwargs):
    """Use the same journal without sharing a connection between threads."""
    current = _current.get()
    if current is None:
        return pool.submit(run, *args, **kwargs)
    _, root, writer = current

    def read():
        with closing(_connect(root)) as db:
            token = _current.set((db, root, writer))
            try:
                return run(*args, **kwargs)
            finally:
                _current.reset(token)

    return pool.submit(read)


def capture(channel, mode, run, *, extra=None):
    """Store the reader's output before per-window ownership edits it.

    Guard samples are included in the identity. PCM from a complete voice
    batch stays private in staging and re-enters the normal call assembler.
    """
    current = _current.get()
    if current is None:
        return run()
    db, root, writer = current
    key = hashlib.sha256(
        repr(
            (
                channel.candidate.centre_hz,
                channel.candidate.width_hz,
                channel.rate_hz,
                channel.times,
                mode,
            )
        ).encode()
    )
    iq = channel.iq
    key.update(memoryview(iq).cast("B"))
    extra_iq = extra.iq if extra is not None else None
    shared = extra_iq is iq
    if extra_iq is not None and not shared:
        key.update(memoryview(extra_iq).cast("B"))
    # A shared buffer gets a new key, not the old key for absent context.
    # Old shared-buffer windows are decoded again; other keys are unchanged.
    name = ("shared:" if shared else "") + key.hexdigest()
    previous = db.execute("select result from batches where key=?", (name,)).fetchone()
    if previous:
        rows, media = json.loads(previous[0])
        if all(valid(root / item[0], item[1]) for item in media):
            events, counts = rows
            return [(kind, row) for kind, row in events], tuple(counts) if counts else None
    answer = run()
    media = []
    for kind, row in answer[0]:
        if kind == "calls" and row.get("file"):
            file = root / "audio" / row["file"]
            with file.open("rb") as source:
                os.fsync(source.fileno())
                media.append(
                    (str(file.relative_to(root)), hashlib.file_digest(source, "sha256").hexdigest())
                )
        if isinstance(row.get("decoded"), dict) and row["decoded"].get("file"):
            return answer
    try:
        value = json.dumps((answer, media), allow_nan=False)
    except ValueError, TypeError:
        # Optional readers may return values with no lossless JSON form.
        # Re-run those readers after an interruption.
        return answer
    with writer, db:
        db.execute("insert or replace into batches values(?,?)", (name, value))
    return answer


def valid(file, expected):
    try:
        source = _regular(file)
    except OSError, ValueError:
        return False
    with source:
        return hashlib.file_digest(source, "sha256").hexdigest() == expected

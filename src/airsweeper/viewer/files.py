"""Stored files, found by public identifier and never by a path that a caller gives.

A share can stop answering, and a read that waits for it cannot be interrupted. So no file is
touched on the event loop or in a shared thread pool. Each folder has a few threads of its own, and
a request gives up when its read makes no progress. The rest of the viewer does not notice.

Which calls may be heard is decided in Files._call, and nothing here returns audio without it.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from airsweeper import listen_enhance, telemetry
from airsweeper.viewer import content, ids
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.settings import Root, Settings

# A read without progress for this long means that the share is away. The page must know within two
# seconds, and that includes the time to find the item.
QUIET_SECONDS = 1.0
THREADS = 8  # for each folder. A thread that hangs keeps its place until the share answers
CHUNK = 256 << 10
MOST_AUDIO = 64 << 20
MOST_MANIFEST = 16 << 20
MOST_HELD = 256 << 20  # audio in memory for all replies together, until each has been sent
_KEPT_DIGESTS = 512  # verified metadata only, never payloads or open files
CLEAN_SECONDS = 300
MOST_CLEANS = 4  # different calls being cleaned or waiting for it. One runs at a time

ANALOGUE = frozenset(
    (
        *("airband-am", "military-am", "am", "nfm", "amateur-fm", "repeater-fm", "marine-fm"),
        *("business-fm", "short-fm", "usb", "lsb", "broadcast-fm"),
    )
)
DIGITAL = frozenset(
    ("dmr", "dpmr", "nxdn48", "nxdn96", "p25", "p25p2", "fusion", "dstar", "m17", "x2")
)
# A type that is not listed never returns audio. Broadcast FM is opt-in in harvest.
AUDIBLE = ANALOGUE | DIGITAL

# What a mount reports when the other side has gone, instead of waiting.
_AWAY = {
    errno.EIO,
    errno.ESTALE,
    errno.ETIMEDOUT,
    errno.ENOTCONN,
    errno.ECONNABORTED,
    errno.ECONNREFUSED,
    errno.ECONNRESET,
    errno.EHOSTDOWN,
    errno.EHOSTUNREACH,
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.ENODEV,
}

type Step = Callable[[], None]  # a read calls this before each thing it asks of the share


def _offline() -> Problem:
    return Problem("storage_offline", "The storage is not answering.", 503, retry=True)


def _not_mounted() -> Problem:
    message = "The storage folder is not there or is empty. Its share may not be connected."
    return Problem("storage_missing", message, 503, retry=True)


def _refused() -> Problem:
    return Problem("file_refused", "The stored place of this file is not allowed.", 403)


def _unreadable() -> Problem:
    return Problem("file_unreadable", "The file is there but cannot be read.", 500)


def _changed() -> Problem:
    return Problem("file_changed", "The file is not the one that was stored.", 409)


def _code(problem: Problem) -> str:
    return str(problem.body["error"]["code"])


class Space:
    """The share of MOST_HELD that one audio takes. It is given back when nothing uses the audio."""

    _lock = threading.RLock()  # the collector may run __del__ while this thread holds it
    _held = 0

    def __init__(self, size: int) -> None:
        self._size = 0
        with Space._lock:
            if Space._held + size > MOST_HELD:
                message = "Too much audio is being sent at once."
                raise Problem("audio_busy", message, 503, retry=True)
            Space._held += size
            self._size = size

    def free(self) -> None:
        with Space._lock:
            Space._held -= self._size
            self._size = 0

    __del__ = free


class _Dropped(Exception):
    """The request that wanted this read has gone."""


class _Job:
    def __init__(self, asked: float, patience: float) -> None:
        self.patience = patience
        # Waiting for a thread counts as no progress, so that two waits do not add up.
        self.progress = asked
        self.started = False
        self.dropped = False

    def step(self) -> None:
        if self.dropped:
            raise _Dropped
        if self.started:  # the step before this one was answered
            self.progress = time.monotonic()
        self.started = True

    def quiet(self) -> bool:
        return time.monotonic() - self.progress > self.patience


class Lane:
    """The threads of one folder. They are daemons, so one that hangs cannot stop an exit."""

    def __init__(self, patience: float = QUIET_SECONDS) -> None:
        self._patience = patience
        self._jobs: set[_Job] = set()

    async def run[T](self, work: Callable[[Step], T]) -> T:
        """Run work(step) in a thread, or raise storage_offline when it stops making progress."""
        asked = time.monotonic()
        while len(self._jobs) >= THREADS:
            if all(job.quiet() for job in self._jobs):
                raise _offline()
            if time.monotonic() - asked > self._patience:
                message = "The storage is busy."
                raise Problem("storage_busy", message, 503, retry=True)
            await asyncio.sleep(0.02)
        job = _Job(asked, self._patience)
        self._jobs.add(job)
        loop = asyncio.get_running_loop()
        done: asyncio.Future[tuple[T | None, BaseException | None]] = loop.create_future()

        def finish(result: T | None, error: BaseException | None) -> None:
            self._jobs.discard(job)
            if not done.done():
                done.set_result((result, error))

        def body() -> None:
            result, error = None, None
            try:
                result = work(job.step)
            except BaseException as caught:  # noqa: BLE001 - it is raised again in the request
                error = caught
            with suppress(RuntimeError):  # the server has stopped meanwhile
                loop.call_soon_threadsafe(finish, result, error)

        try:
            threading.Thread(target=body, name="viewer-files", daemon=True).start()
        except RuntimeError:
            self._jobs.discard(job)
            raise _offline() from None
        try:
            while not done.done():
                left = job.progress + self._patience - time.monotonic()
                if left <= 0:
                    raise _offline()
                await asyncio.wait((done,), timeout=left)
        finally:
            job.dropped = True
        result, error = done.result()
        if isinstance(error, OSError):
            # The system's own text holds the path, so it goes no further.
            raise _offline() if error.errno in _AWAY else _unreadable() from None
        if error is not None:
            raise error
        return result  # ty: ignore[invalid-explicit-return]


def _empty(folder: int) -> bool:
    with os.scandir(folder) as entries:
        return next(entries, None) is None


def _open_root(root: Path) -> int:
    try:
        return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        raise _not_mounted() from None


def _open(root: Path, parts: tuple[str, ...], step: Step) -> int:
    """Open a file one name at a time from the root, so that no link can lead out of it."""
    step()
    top = _open_root(root)
    folder = top
    try:
        for i, name in enumerate(parts):
            step()
            last = i == len(parts) - 1
            kind = os.O_NONBLOCK if last else os.O_DIRECTORY
            try:
                found = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | kind, dir_fd=folder
                )
            except FileNotFoundError:
                step()
                if _empty(top):  # an empty mount point must not look like a missing file
                    raise _not_mounted() from None
                if last:
                    raise Problem("file_missing", "The file is no longer there.", 404) from None
                message = "The folder of this file is no longer there."
                raise Problem("folder_missing", message, 404) from None
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):  # a link, or not a folder
                    raise _refused() from None
                raise
            if last:
                return found
            if folder != top:
                os.close(folder)
            folder = found
        raise _refused()
    finally:
        if folder != top:
            os.close(folder)
        os.close(top)


def _info(file: int, most: int, step: Step) -> os.stat_result:
    step()
    info = os.fstat(file)
    if not stat.S_ISREG(info.st_mode):
        raise _refused()
    if not 0 < info.st_size <= most:
        raise _unreadable()
    return info


def _scan(
    root: Path,
    parts: tuple[str, ...],
    most: int,
    step: Step,
    take: Callable[[bytes], object],
    begin: Callable[[int], object] = lambda size: None,
) -> int:
    """Pass a file on in pieces, after begin(size). Gives its size. Nothing is kept here."""
    file = _open(root, parts, step)
    try:
        info = _info(file, most, step)
        begin(info.st_size)
        size = 0
        while size <= info.st_size:
            step()
            part = os.read(file, CHUNK)
            if not part:
                break
            size += len(part)
            take(part)
        if size != info.st_size:
            raise _changed()  # somebody is writing it
        return size
    finally:
        os.close(file)


def _listed(root: Path, parts: tuple[str, ...], sealed: bool, step: Step) -> str | None:
    """The digest that the manifest beside the audio folder gives for this file.

    A harvest seals each result with a manifest, so there a missing one is a fault. An older store
    has none, and then there is no digest.
    """
    if len(parts) < 2 or parts[-2] != "audio":
        if sealed:  # the root starts below the manifest
            raise _refused()
        return None
    folder = parts[:-2]
    try:
        data = bytearray()
        _scan(root, (*folder, "manifest.json"), MOST_MANIFEST, step, data.extend)
    except Problem as problem:
        if _code(problem) != "file_missing":
            raise
        if sealed:
            raise _changed() from None
        return None
    try:
        digest = json.loads(data)["files"]["/".join(parts[-2:])]
    except ValueError, KeyError, TypeError, RecursionError:
        raise _changed() from None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise _changed()
    return digest


@dataclass(frozen=True, slots=True)
class Checked:
    """What a file was when it was read. Its bytes are not kept, so this may wait for anything."""

    size: int
    digest: str
    listed: bool  # the bytes match the manifest that was sealed with them

    @property
    def etag(self) -> str:
        """The exact validator a player can send in If-Range."""
        return f'"{self.digest}"'


@dataclass(frozen=True, slots=True)
class Audio(Checked):
    """Audio on its way to a player. Keep this object until the last byte has been sent."""

    data: bytearray
    space: Space


def _check(
    root: Path,
    parts: tuple[str, ...],
    listed: str | None,
    step: Step,
    take: Callable[[bytes], object] = lambda part: None,
    begin: Callable[[int], object] = lambda size: None,
) -> Checked:
    digest = hashlib.sha256()

    def both(part: bytes) -> None:
        digest.update(part)
        take(part)

    size = _scan(root, parts, MOST_AUDIO, step, both, begin)
    if listed not in (None, digest.hexdigest()):
        raise _changed()
    return Checked(size, digest.hexdigest(), listed is not None)


def _load(root: Path, parts: tuple[str, ...], listed: str | None, step: Step) -> Audio:
    """The same with the bytes, once there is space for them."""
    data = bytearray()
    spaces: list[Space] = []
    try:
        found = _check(
            root, parts, listed, step, data.extend, lambda size: spaces.append(Space(size))
        )
    except BaseException:
        data.clear()
        for space in spaces:  # the error may keep this frame for a while
            space.free()
        raise
    return Audio(found.size, found.digest, found.listed, data, spaces[0])


type _Version = tuple[int, int, int, int, int]


def _version(info: os.stat_result) -> _Version:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verified_digest(file: int, info: os.stat_result, step: Step) -> str:
    digest = hashlib.sha256()
    left = info.st_size
    while left:
        step()
        part = os.read(file, min(CHUNK, left))
        if not part:
            raise _changed()
        digest.update(part)
        left -= len(part)
    step()
    if _version(os.fstat(file)) != _version(info):
        raise _changed()
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class StoredAudio:
    """Audio metadata and a bounded read of the exact version that supplies it."""

    size: int
    digest: str | None
    read: Callable[[int, int], Awaitable[bytes]]

    @property
    def etag(self) -> str | None:
        """A cold HEAD on an older file without a manifest has no known validator."""
        return f'"{self.digest}"' if self.digest else None


@dataclass(frozen=True, slots=True)
class _Call:
    key: str
    recording: str
    protocol: str
    path: str


class Files:
    def __init__(self, settings: Settings, db: Database) -> None:
        self._settings = settings
        self._db = db
        self._lanes = {name: Lane() for name in (*settings.roots, "copies")}
        self._digests: OrderedDict[tuple[Path, tuple[str, ...], _Version], str] = OrderedDict()
        self._digest_lock = threading.Lock()
        self._cleaning = asyncio.Lock()
        self._cleans: dict[_Call, asyncio.Task[None]] = {}

    async def close(self) -> None:
        """Stop cleaning. A copy that is not finished leaves nothing behind."""
        for job in self._cleans.values():
            job.cancel()
        await asyncio.gather(*self._cleans.values(), return_exceptions=True)

    async def _call(self, key: str, recording: str) -> _Call:
        """The one gate to stored audio. It reads the item again for every request."""
        async with self._db.read() as conn:
            found = await ids.find(conn, key, recording)
            if not found["items"]:
                raise Problem("no_item", "This item is not in the search copy.", 404)
            if found["several"]:
                message = "This key is in more than one recording. Say which one."
                raise Problem("several_items", message, 409)
            [item] = found["items"]
            rows = await conn.execute(
                f"""SELECT e.kind::text,{content.ENCRYPTED},p.name,c.mp3 FROM event e
                JOIN recording r ON r.id=e.recording_id LEFT JOIN protocol p ON p.id=e.protocol_id
                LEFT JOIN call c ON c.event_id=e.id
                WHERE e.uid=%s AND e.event_key=%s AND r.uid=%s""",
                (item["key"][:32], item["key"], ids.recording(item["recording"])),
            )
            row = await rows.fetchone()
        assert row, "both statements read one snapshot"
        kind, encrypted, protocol, path = row
        if encrypted:
            message = "This call is encrypted, so it has no audio."
            raise Problem("encrypted", message, 403)
        if kind != "call":
            raise Problem("no_audio", "Only calls have audio.", 404)
        if protocol not in AUDIBLE:
            raise Problem("left_out", "Audio of this type is not kept or played.", 403)
        if not path:
            raise Problem("not_stored", "No audio was stored for this call.", 404)
        return _Call(item["key"], item["recording"], protocol, path)

    def _place(self, path: str) -> tuple[str, Root, tuple[str, ...]]:
        """Turn a stored path into a root and the names below it, without touching a file."""
        matches = []
        for name in ("audio", "older_audio"):
            if root := self._settings.roots.get(name):
                prefix = root.prefix.rstrip("/") + "/"
                if path.startswith(prefix):
                    matches.append((len(prefix), name, root))
        if not matches:
            message = "No folder is set for the place where this file was stored."
            raise Problem("no_folder", message, 404)
        length, name, root = max(matches, key=lambda match: match[0])
        parts = tuple(path[length:].split("/"))
        if any(part in ("", ".", "..") or "\0" in part for part in parts):
            raise _refused()
        if not parts[-1].endswith(".mp3"):
            raise _refused()
        return name, root, parts

    async def _original[T](
        self, call: _Call, read: Callable[[Path, tuple[str, ...], str | None, Step], T]
    ) -> T:
        """Run read(root, names, listed digest, step) on the file of this call."""
        name, root, parts = self._place(call.path)
        # A harvest writes PLAN/NUMBER/ATTEMPT/audio/FILE.
        sealed = bool(re.search(r"/[0-9a-f]{64}/[0-9]+/[0-9]+/audio/[^/]+$", call.path))

        def work(step: Step) -> T:
            return read(root.folder, parts, _listed(root.folder, parts, sealed, step), step)

        return await self._lanes[name].run(work)

    def _playable(
        self, lane: Lane, *, head: bool
    ) -> Callable[[Path, tuple[str, ...], str | None, Step], StoredAudio]:
        def prepare(
            root: Path, parts: tuple[str, ...], listed: str | None, step: Step
        ) -> StoredAudio:
            file = _open(root, parts, step)
            try:
                info = _info(file, MOST_AUDIO, step)
                version = _version(info)
                key = root, parts, version
                with self._digest_lock:
                    digest = self._digests.get(key)
                if digest is None and not head:
                    digest = _verified_digest(file, info, step)
                if digest is not None and listed not in (None, digest):
                    raise _changed()
                if digest is not None:
                    with self._digest_lock:
                        self._digests[key] = digest
                        self._digests.move_to_end(key)
                        if len(self._digests) > _KEPT_DIGESTS:
                            self._digests.popitem(last=False)
            finally:
                os.close(file)

            async def read(offset: int, size: int) -> bytes:
                def piece(step: Step) -> bytes:
                    # Open and close on the same worker, even if the request is cancelled while
                    # storage is not answering. Never send bytes of a replacement file.
                    file = _open(root, parts, step)
                    try:
                        if _version(_info(file, MOST_AUDIO, step)) != version:
                            raise _changed()
                        step()
                        part = os.pread(file, size, offset)
                        step()
                        if not part or _version(os.fstat(file)) != version:
                            raise _changed()
                        return part
                    finally:
                        os.close(file)

                return await lane.run(piece)

            return StoredAudio(info.st_size, digest or listed, read)

        return prepare

    async def playback(
        self, key: str, recording: str = "", *, cleaned: bool = False, head: bool = False
    ) -> StoredAudio:
        """Find the audio for an HTTP reply without loading it into memory."""
        call = await self._call(key, recording)
        if cleaned:
            self._cleanable(call)
        name, _, _ = self._place(call.path)
        lane = self._lanes[name]
        original = await self._original(call, self._playable(lane, head=head))
        if not cleaned:
            return original
        if original.digest is None:
            # The older store has no manifest. Its copy is named by content, so a cold
            # HEAD for that copy needs a bounded scan of the original to find it.
            original = await self._original(call, self._playable(lane, head=False))
        assert original.digest is not None
        copy = await self._copy(original.digest, self._playable(self._lanes["copies"], head=head))
        if not copy:
            raise Problem("not_cleaned", "No cleaned copy has been made yet.", 404)
        return copy

    async def audio(self, key: str, recording: str = "", *, cleaned: bool = False) -> Audio:
        """The original audio of a call, or the cleaned copy that was made from it."""
        call = await self._call(key, recording)
        if not cleaned:
            return await self._original(call, _load)
        self._cleanable(call)
        original = await self._original(call, _check)
        copy = await self._copy(original.digest, _load)
        if not copy:
            raise Problem("not_cleaned", "No cleaned copy has been made yet.", 404)
        return copy

    async def audio_state(self, key: str, recording: str = "") -> dict[str, Any]:
        """Whether the original and the cleaned copy can be played now, and if not, why."""
        call = None
        try:
            call = await self._call(key, recording)
            original = await self._original(call, _check)
        except Problem as problem:
            if call is None and _code(problem) in ("no_item", "several_items"):
                raise
            state = _state(problem)
            return {"original": state, "cleaned": state}
        state = {
            "state": "available",
            "checked": original.listed,
            "bytes": original.size,
            "etag": original.etag,
        }
        try:
            self._cleanable(call)
            copy = await self._copy(original.digest, _check)
        except Problem as problem:
            return {"original": state, "cleaned": _state(problem)}
        cleaned = (
            {"state": "available", "bytes": copy.size, "etag": copy.etag}
            if copy
            else {"state": "not_made"}
        )
        return {"original": state, "cleaned": cleaned}

    def _cleanable(self, call: _Call) -> tuple[Path, ...]:
        """The Python and the model that make cleaned copies."""
        if call.protocol not in ANALOGUE:
            message = "Only analogue calls have a cleaned copy."
            raise Problem("cleaning_not_for_type", message, 409)
        if not self._settings.copies or not self._settings.cleaner:
            raise Problem("cleaning_off", "Cleaning is not set up on this viewer.", 409)
        return self._settings.cleaner

    def _copy_name(self, digest: str) -> Path:
        # By content and model, so that a moved folder keeps its copies and new audio gets a new one.
        return Path(listen_enhance.SHA256, digest)

    async def _copy[T](
        self, digest: str, read: Callable[[Path, tuple[str, ...], str | None, Step], T]
    ) -> T | None:
        """Run read on the cleaned copy of the audio with this digest, if there is one."""

        def work(private: Path, step: Step) -> T | None:
            path = listen_enhance.listening_copy(self._copy_name(digest), private)
            return read(private, (path.name,), None, step) if path else None

        return await self._in_copies(work)

    async def _in_copies[T](self, work: Callable[[Path, Step], T]) -> T:
        """Run work(folder, step) once the copies folder is known to be private and separate."""
        copies = self._settings.copies
        assert copies
        roots = [name for name in ("audio", "older_audio") if name in self._settings.roots]

        async def real(name: str) -> Path:
            def resolve(step: Step) -> Path:
                step()
                return self._settings.roots[name].folder.resolve()

            return await self._lanes[name].run(resolve)

        # A folder in the settings may be a link, and only its real place can be compared. Each is
        # resolved in its own threads. If one does not answer, nothing is known, so this stops.
        places = await asyncio.gather(*(real(name) for name in roots))

        def checked(step: Step) -> T:
            step()
            folder = copies
            for place in places:
                try:
                    folder = listen_enhance.private_copies(copies, place)
                except FileNotFoundError:
                    raise _not_mounted() from None
                except ValueError:
                    message = "The folder for cleaned copies must be private and separate."
                    raise Problem("copies_not_private", message, 500) from None
            step()
            return work(folder, step)

        return await self._lanes["copies"].run(checked)

    async def clean(self, key: str, recording: str = "") -> None:
        """Make the cleaned copy with "listen enhance", unless there is one.

        A request joins the job of the same call. No audio is read before a job is admitted, and a
        waiting job holds none.
        """
        call = await self._call(key, recording)
        self._cleanable(call)
        job = self._cleans.get(call)
        if not job:
            if len(self._cleans) >= MOST_CLEANS:
                message = "Other calls are being cleaned. Try again when they are done."
                raise Problem("cleaning_busy", message, 503, retry=True)
            job = asyncio.create_task(self._clean(call))
            self._cleans[call] = job

            def ended(job: asyncio.Task[None]) -> None:
                del self._cleans[call]
                if not job.cancelled():
                    job.exception()  # seen, also when every request has gone

            job.add_done_callback(ended)
        await asyncio.shield(job)

    async def _clean(self, call: _Call) -> None:
        async with self._cleaning:
            call = await self._call(call.key, call.recording)  # it may have changed in the queue
            python, model = self._cleanable(call)
            with tempfile.TemporaryDirectory() as scratch:
                await self._make(call, Path(scratch, "original.mp3"), python, model)

    async def _make(self, call: _Call, source: Path, python: Path, model: Path) -> None:
        # The program reads checked bytes from this machine, never from the share.
        def spool(root: Path, parts: tuple[str, ...], listed: str | None, step: Step) -> Checked:
            with source.open("xb") as stream:
                return _check(root, parts, listed, step, stream.write)

        original = await self._original(call, spool)
        failed = Problem("cleaning_failed", "The cleaned copy could not be made.", 500)

        def prepare(folder: Path, step: Step) -> Path:
            try:
                listen_enhance._model(model, False)
            except OSError, ValueError:
                raise failed from None
            return listen_enhance._copy_path(self._copy_name(original.digest), folder)

        if await self._copy(original.digest, _check):
            return
        target = await self._in_copies(prepare)
        # The cleaner runs beside the request, not in the background worker process.
        telemetry.init("radio-viewer", instance="server", source=__file__)
        task = telemetry.start(kind="command")
        began = time.monotonic()
        process = None
        try:
            try:
                process = await asyncio.create_subprocess_exec(
                    python,
                    "-I",
                    listen_enhance.__file__,
                    model,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,  # its messages can hold paths
                )
            except OSError:
                raise failed from None
            try:
                async with asyncio.timeout(CLEAN_SECONDS):
                    await process.communicate(json.dumps([[str(source), str(target)]]).encode())
            except OSError:  # a time limit is one too. The copy below decides
                pass
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        finally:
            code = process.returncode if process else None
            task.child("python", time.monotonic() - began, code)
            task.finish(error="ExitCode" if code else "MissingTool" if code is None else None)
        if not await self._copy(original.digest, _check):
            raise failed

    async def states(self) -> dict[str, Any]:
        """Whether each folder in the settings answers, all asked at the same time."""

        async def one(name: str, folder: Path) -> tuple[str, dict[str, str]]:
            def work(step: Step) -> bool:
                step()
                top = _open_root(folder)
                try:
                    step()
                    return _empty(top)
                finally:
                    os.close(top)

            try:
                empty = await self._lanes[name].run(work)
                state = "storage_missing" if empty and name != "copies" else "available"
            except Problem as problem:
                state = _code(problem)
            return name, {"state": state, "checked": stamp(datetime.now(UTC))}

        folders = {name: root.folder for name, root in self._settings.roots.items()}
        if self._settings.copies:
            folders["copies"] = self._settings.copies
        return dict(await asyncio.gather(*(one(*folder) for folder in folders.items())))


def _state(problem: Problem) -> dict[str, Any]:
    error = problem.body["error"]
    return {"state": error["code"], "message": error["message"], "retry": error["retry"]}

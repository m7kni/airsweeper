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
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from airsweeper import listen_enhance
from airsweeper.viewer import ids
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
CLEAN_SECONDS = 300

ANALOGUE = frozenset(
    (
        *("airband-am", "military-am", "am", "nfm", "amateur-fm", "repeater-fm", "marine-fm"),
        *("business-fm", "short-fm", "usb", "lsb"),
    )
)
DIGITAL = frozenset(
    ("dmr", "dpmr", "nxdn48", "nxdn96", "p25", "p25p2", "fusion", "dstar", "m17", "x2")
)
# A type that is not listed never returns audio. That covers broadcast FM and every new type.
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


class _Dropped(Exception):
    """The request that wanted this read has gone."""


class _Job:
    def __init__(self, asked: float) -> None:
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
        return time.monotonic() - self.progress > QUIET_SECONDS


class Lane:
    """The threads of one folder. They are daemons, so one that hangs cannot stop an exit."""

    def __init__(self) -> None:
        self._jobs: set[_Job] = set()

    async def run[T](self, work: Callable[[Step], T]) -> T:
        """Run work(step) in a thread, or raise storage_offline when it stops making progress."""
        asked = time.monotonic()
        while len(self._jobs) >= THREADS:
            if all(job.quiet() for job in self._jobs):
                raise _offline()
            if time.monotonic() - asked > QUIET_SECONDS:
                message = "The storage is busy."
                raise Problem("storage_busy", message, 503, retry=True)
            await asyncio.sleep(0.02)
        job = _Job(asked)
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
                left = job.progress + QUIET_SECONDS - time.monotonic()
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


def _read(root: Path, parts: tuple[str, ...], most: int, step: Step) -> bytes:
    file = _open(root, parts, step)
    try:
        step()
        info = os.fstat(file)
        if not stat.S_ISREG(info.st_mode):
            raise _refused()
        if not 0 < info.st_size <= most:
            raise _unreadable()
        data = bytearray()
        while len(data) <= info.st_size:
            step()
            part = os.read(file, CHUNK)
            if not part:
                break
            data += part
        if len(data) != info.st_size:
            raise _changed()  # somebody is writing it
        return bytes(data)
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
        data = _read(root, (*folder, "manifest.json"), MOST_MANIFEST, step)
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
    if not isinstance(digest, str):
        raise _changed()
    return digest


@dataclass(frozen=True, slots=True)
class Audio:
    data: bytes
    digest: str
    checked: bool  # the bytes match the manifest that was sealed with them


@dataclass(frozen=True, slots=True)
class _Call:
    protocol: str
    path: str


class Files:
    def __init__(self, settings: Settings, db: Database) -> None:
        self._settings = settings
        self._db = db
        self._lanes = {name: Lane() for name in (*settings.roots, "copies")}
        self._cleaning = asyncio.Lock()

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
                """SELECT e.kind::text,e.encrypted,p.name,c.status,c.mp3 FROM event e
                JOIN recording r ON r.id=e.recording_id LEFT JOIN protocol p ON p.id=e.protocol_id
                LEFT JOIN call c ON c.event_id=e.id
                WHERE e.uid=%s AND e.event_key=%s AND r.uid=%s""",
                (item["key"][:32], item["key"], ids.recording(item["recording"])),
            )
            row = await rows.fetchone()
        assert row, "both statements read one snapshot"
        kind, encrypted, protocol, status, path = row
        if encrypted or (status or "").startswith("encrypted"):
            message = "This call is encrypted, so it has no audio."
            raise Problem("encrypted", message, 403)
        if kind != "call":
            raise Problem("no_audio", "Only calls have audio.", 404)
        if protocol not in AUDIBLE:
            raise Problem("left_out", "Audio of this type is not kept or played.", 403)
        if not path:
            raise Problem("not_stored", "No audio was stored for this call.", 404)
        return _Call(protocol, path)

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

    async def _original(self, call: _Call) -> Audio:
        name, root, parts = self._place(call.path)
        # A harvest writes PLAN/NUMBER/ATTEMPT/audio/FILE.
        sealed = bool(re.search(r"/[0-9a-f]{64}/[0-9]+/[0-9]+/audio/[^/]+$", call.path))

        def work(step: Step) -> Audio:
            listed = _listed(root.folder, parts, sealed, step)
            data = _read(root.folder, parts, MOST_AUDIO, step)
            digest = hashlib.sha256(data).hexdigest()
            if listed not in (None, digest):
                raise _changed()
            return Audio(data, digest, listed is not None)

        return await self._lanes[name].run(work)

    async def audio(self, key: str, recording: str = "", *, cleaned: bool = False) -> Audio:
        """The original audio of a call, or the cleaned copy that was made from it."""
        call = await self._call(key, recording)
        original = await self._original(call)
        if not cleaned:
            return original
        self._cleanable(call)
        copy = await self._copy(original.digest)
        if not copy:
            raise Problem("not_cleaned", "No cleaned copy has been made yet.", 404)
        return copy

    async def audio_state(self, key: str, recording: str = "") -> dict[str, Any]:
        """Whether the original and the cleaned copy can be played now, and if not, why."""
        call = None
        try:
            call = await self._call(key, recording)
            original = await self._original(call)
        except Problem as problem:
            if call is None and _code(problem) in ("no_item", "several_items"):
                raise
            state = _state(problem)
            return {"original": state, "cleaned": state}
        state = {"state": "available", "checked": original.checked, "bytes": len(original.data)}
        try:
            self._cleanable(call)
            copy = await self._copy(original.digest)
        except Problem as problem:
            return {"original": state, "cleaned": _state(problem)}
        cleaned = {"state": "available", "bytes": len(copy.data)} if copy else {"state": "not_made"}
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

    async def _copy(self, digest: str) -> Audio | None:
        def work(step: Step) -> Audio | None:
            step()
            private = self._private()
            step()
            path = listen_enhance.listening_copy(self._copy_name(digest), private)
            if path is None:
                return None
            data = _read(private, (path.name,), MOST_AUDIO, step)
            return Audio(data, hashlib.sha256(data).hexdigest(), False)

        return await self._lanes["copies"].run(work)

    def _private(self) -> Path:
        folder = self._settings.copies
        assert folder
        for name in ("audio", "older_audio"):
            if root := self._settings.roots.get(name):
                try:
                    folder = listen_enhance.private_copies(folder, root.folder)
                except FileNotFoundError:
                    raise _not_mounted() from None
                except ValueError:
                    message = "The folder for cleaned copies must be private and separate."
                    raise Problem("copies_not_private", message, 500) from None
        return folder

    async def clean(self, key: str, recording: str = "") -> None:
        """Make the cleaned copy with "listen enhance", unless there is one."""
        call = await self._call(key, recording)
        python, model = self._cleanable(call)
        original = await self._original(call)
        failed = Problem("cleaning_failed", "The cleaned copy could not be made.", 500)

        def prepare(step: Step) -> Path:
            step()
            folder = self._private()
            step()
            try:
                listen_enhance._model(model, False)
            except OSError, ValueError:
                raise failed from None
            return listen_enhance._copy_path(self._copy_name(original.digest), folder)

        async with self._cleaning:  # one at a time, and a second request finds the first one's copy
            if await self._copy(original.digest):
                return
            target = await self._lanes["copies"].run(prepare)
            with tempfile.TemporaryDirectory() as scratch:
                # The program reads checked bytes from this machine, never from the share.
                source = Path(scratch, "original.mp3")
                source.write_bytes(original.data)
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
            if not await self._copy(original.digest):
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

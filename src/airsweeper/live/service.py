"""Who has which radio, and what each one is doing. All state is here or on the disk, never in a browser."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
import sys
import time
from collections import deque
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from airsweeper.config import Config, ConfigError, Radio
from airsweeper.live import records
from airsweeper.live.metrics import Metrics
from airsweeper.live.records import Recording, Records
from airsweeper.reductions import configured
from airsweeper.sigmf import RecordingError, meta_path
from airsweeper.sources import lock
from airsweeper.sources.base import RadioInfo
from airsweeper.storage import Folder

GUARD = (sys.executable, "-m", "airsweeper.live.guard")  # before the command, whichever that is
COMMAND = (sys.executable, "-m", "airsweeper.live.radio")
ANSWER_S = 10.0  # for a radio process to answer
HANGS_S = 2.5  # for it to end when it should
LOOK_S = 0.1
ROOM_S = 2.0
RETRY_S = 10.0
QUEUE = 50
SAVE_ERRORS = (OSError, sqlite3.Error, RecordingError)


class Refused(Exception):
    """Something that cannot be done now. The message is for the person who asked."""

    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code, self.status = code, status


class CaptureInterrupted(Refused):
    """The request failed after allocation. Saving will report the capture outcome."""


@dataclass(frozen=True, slots=True)
class Message:
    kind: str
    head: dict[str, Any]
    data: bytes = b""


class _EventFeed:
    """Keep control notices in order and only the latest status and spectrum."""

    def __init__(self) -> None:
        self._notices: deque[Message] = deque()
        self._latest: dict[str, Message] = {}
        self._ready = asyncio.Event()

    def put(self, message: Message) -> None:
        if message.kind in ("warning", "released"):
            self._notices.append(message)
            if message.kind == "released":
                self._latest.clear()  # nothing pending still describes this radio session
        else:
            self._latest[message.kind] = message
        self._ready.set()

    async def get(self) -> Message:
        while not (self._notices or self._latest):
            self._ready.clear()
            await self._ready.wait()
        if self._notices:
            return self._notices.popleft()
        return self._latest.pop(next(iter(self._latest)))


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")


def check(config: Config) -> list[Radio]:
    """The radios that the live service may open. The owner names each one."""
    live = config.live
    known = {radio.label: radio for radio in config.radios}
    if not live.labels:
        raise ConfigError("live.labels must name the radios that may be used live")
    for label in live.labels:
        if label not in known:
            raise ConfigError(f"live.labels: there is no [[radio]] called {label}")
        if records.label_of(label) in known:
            raise ConfigError(f"the label {records.label_of(label)} is kept for live recordings")
    if len(set(live.labels)) != len(live.labels):
        raise ConfigError("live.labels names a radio twice")
    if not 0 < live.port < 65536:
        raise ConfigError("live.port must be from 1 to 65535")
    if live.warning_s < 0 or live.idle_s <= 0 or live.longest_s < 1:
        raise ConfigError(
            "live: warning_s cannot be below 0, idle_s must be above 0 and longest_s at least 1"
        )
    return [known[label] for label in live.labels]


class Station:
    """One radio. Every change goes through here, one at a time, whichever browser asked."""

    def __init__(self, service: Service, radio: Radio) -> None:
        self.service, self.radio = service, radio
        self.initial = None
        if radio.driver == "sdrplay":
            try:
                self.initial = configured(radio.gains, agc=bool(radio.agc))
            except ValueError as error:
                raise ConfigError(str(error)) from error
        self.keys: list[str] = []
        self.starts: list[float] = []
        self.recording: Recording | None = None
        self.fault = ""
        self.facts: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self._child: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._opened: asyncio.Future[None] | None = None
        self._asked: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._number = 0
        self._opening_at = 0.0
        self._session_at = 0.0
        self._turn = asyncio.Lock()
        self._queues: dict[asyncio.Queue[Message | None], tuple[str, ...]] = {}
        self._events: set[_EventFeed] = set()
        self._used = time.monotonic()
        self._due_since = 0.0
        self._warned = 0.0
        self._room_at = 0.0
        self._keys_at = 0.0
        self._said: tuple[float, dict[str, Any]] = (0.0, {})

    # what others see

    @property
    def due(self) -> bool:
        return any(at <= time.time() + lock.RELEASE_S for at in self.starts)

    @property
    def next(self) -> float | None:
        return min((at for at in self.starts if at > time.time()), default=None)

    def status(self) -> dict[str, Any]:
        plan = self.due
        state = (
            "planned" if plan
            else "recording" if self.recording
            else "listening" if self._child and self.facts
            else "opening" if self._child
            else "fault" if self.fault
            else "free"
        )  # fmt: skip
        soon = self.next
        warning = None
        if soon and soon - time.time() <= self.service.config.live.warning_s:
            message = f"A planned recording takes this radio at {_iso(soon)}."
            warning = {"at": _iso(soon), "message": message}
        facts = {
            name: self.facts.get(name)
            for name in (
                "hz",
                "mode",
                "centre_hz",
                "rate_hz",
                "gain",
                "usable_hz",
                "width_hz",
                "squelch_dbfs",
                "second",
                "vfo",
                "levels",
                "overload",
            )
        }
        if "rfgr" in self.facts:
            for name in ("rfgr", "ifgr", "rf_steps"):
                facts[name] = self.facts[name]
        elif self.initial:
            facts["initial_reductions"] = asdict(self.initial)
        return {
            "radio": self.radio.label,
            "driver": self.radio.driver,
            "state": state,
            "owner": "plan" if plan else "live" if self._child else None,
            **facts,
            "low_hz": self.info.get("low_hz"),
            "high_hz": self.info.get("high_hz"),
            "gains": self.info.get("gains", []),
            "rates": self.info.get("rates", []),
            "recording": self.recording.id if self.recording else None,
            "next_planned": _iso(soon) if soon else None,
            "warning": warning,
            "reason": self.fault,
        }

    @contextmanager
    def hearing(self, *kinds: str) -> Generator[asyncio.Queue[Message | None]]:
        """Receive messages of these kinds. None means that the radio was given up."""
        queue: asyncio.Queue[Message | None] = asyncio.Queue(QUEUE)
        self._queues[queue] = kinds
        try:
            yield queue
        finally:
            del self._queues[queue]
            self._used = time.monotonic()

    @contextmanager
    def events(self) -> Generator[_EventFeed]:
        """Read notices ahead of status and spectrum without slowing the radio."""
        feed = _EventFeed()
        self._events.add(feed)
        try:
            yield feed
        finally:
            self._events.remove(feed)
            self._used = time.monotonic()

    def _tell(self, message: Message | None) -> None:
        if message is not None and message.kind in ("warning", "released", "status", "spectrum"):
            for feed in self._events:
                feed.put(message)
        for queue, kinds in self._queues.items():
            if message is None or message.kind in kinds:
                if queue.full():
                    queue.get_nowait()  # a slow listener misses something; nobody waits for it
                queue.put_nowait(message)

    # what can be asked

    def _free_for_live(self) -> None:
        if self.due:
            raise Refused("planned", "A planned recording has this radio.")

    async def tune(self, hz: int, mode: str, gain: float | None, **options: Any) -> dict[str, Any]:
        async with self._turn:
            self._look()
            self._free_for_live()
            if options.get("slot") == 1:
                self._require_open()
            else:
                await self._open()
            try:
                await self._ask("tune", hz=hz, mode=mode, gain=gain, **options)
            except Refused:
                if self.initial and not self.facts:
                    # An unavailable first step must not leave the browser stuck opening.
                    await self._close("released")
                raise
            self._used = time.monotonic()
            return self.status()

    async def remove_second(self) -> dict[str, Any]:
        async with self._turn:
            self._look()
            self._free_for_live()
            await self._ask("remove_second")
            return self.status()

    async def record(self, seconds: float) -> Recording:
        async with self._turn:
            self._look()
            self._free_for_live()
            if self.recording:
                raise Refused("recording", f"Recording {self.recording.id} is running already.")
            if not self._child or not self.facts:
                raise Refused("not_tuned", "Tune the radio first.")
            store = self.service.records
            if why := await asyncio.to_thread(store.lacks_room, self.facts, seconds):
                raise Refused("no_room", f"There is no room for this recording: {why}.")
            # The reader can lose the radio and clear its tuning during the disk check.
            self._require_open()
            try:
                one = await asyncio.to_thread(
                    store.begin, self.radio.label, self.radio.driver, self.facts, seconds
                )
            except OSError as error:
                raise Refused("no_room", f"The disk refused it: {error.strerror}.") from error
            self.recording = one
            try:
                await self._ask("record", **one.order(self.service.folder))
            except Refused as error:
                if self.recording is one:
                    self._ended(one, str(error))
                raise CaptureInterrupted(error.code, str(error), error.status) from error
            return one

    async def stop(self, one: Recording, why: str) -> None:
        async with self._turn:
            if self.recording is one:
                with suppress(Refused):  # it can end by itself just now
                    await self._ask("stop", id=one.id, why=why)

    async def release(self, why: str = "released") -> None:
        async with self._turn:
            if self.recording:
                raise Refused(
                    "recording", f"Recording {self.recording.id} is running. Stop it first."
                )
            await self._close(why)

    async def shut(self, why: str) -> None:
        async with self._turn:
            await self._close(why)

    # the radio process

    async def _open(self) -> None:
        if self._child:
            return
        self.fault, self.facts = "", {}
        self._due_since = 0.0
        self._opening_at = time.monotonic()
        self._opened = asyncio.get_running_loop().create_future()
        self._child = await asyncio.create_subprocess_exec(
            *GUARD,
            *self.service.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=1 << 20,
            start_new_session=True,
        )
        self._reader = asyncio.create_task(self._read(self._child))
        await self._send(asdict(self.radio))
        try:
            await asyncio.wait_for(asyncio.shield(self._opened), ANSWER_S)
        except TimeoutError as error:
            await self._kill("the radio did not open in time")
            raise Refused("fault", "The radio did not open in time.") from error

    async def _send(self, order: dict[str, Any]) -> None:
        assert self._child and self._child.stdin
        with suppress(ConnectionError):  # the reader finds out that the process is gone
            self._child.stdin.write(json.dumps(order).encode() + b"\n")
            await self._child.stdin.drain()

    def _require_open(self) -> None:
        if not self._child:
            raise Refused("fault", self.fault or "The radio is not open.")

    async def _ask(self, do: str, **more: Any) -> dict[str, Any]:
        self._require_open()
        self._number += 1
        answer = asyncio.get_running_loop().create_future()
        self._asked[self._number] = answer
        try:
            await self._send({"do": do, "number": self._number, **more})
            return await asyncio.wait_for(answer, ANSWER_S)
        except TimeoutError as error:
            await self._kill("the radio does not answer")
            raise Refused("fault", "The radio does not answer.") from error
        finally:
            self._asked.pop(self._number, None)

    async def _close(self, why: str) -> None:
        reader = self._reader
        if not self._child or not reader:
            return
        with suppress(Refused):
            await self._ask("close", why=why)
        try:
            await asyncio.wait_for(asyncio.shield(reader), HANGS_S)
        except TimeoutError:
            await self._kill(why)

    async def _kill(self, why: str) -> None:
        child, reader = self._child, self._reader
        if child and reader:
            self.fault = why
            await self._end(child)
            await asyncio.shield(reader)

    async def _end(self, child: asyncio.subprocess.Process) -> None:
        if child.returncode is None:
            await asyncio.to_thread(lock.end, child.pid)

    async def _sweep(self, child: asyncio.subprocess.Process) -> None:
        """A guard that was killed could not stop what is below it."""
        if child.returncode is not None and child.returncode < 0:
            for key in self.keys:
                with suppress(OSError):
                    await asyncio.to_thread(lock.clear, key, 0, of=child.pid)

    async def _read(self, child: asyncio.subprocess.Process) -> None:
        """Everything that the process says, until it ends in whatever way."""
        assert child.stdout
        why = ""
        planned = False
        try:
            while line := await child.stdout.readline():
                head = json.loads(line)
                data = await child.stdout.readexactly(head.pop("bytes"))
                kind = head.pop("kind")
                if kind == "gone":
                    why, planned = head["why"], head["planned"]
                else:
                    self._heard(Message(kind, head, data))
        except asyncio.IncompleteReadError, ValueError, KeyError:
            await self._end(child)
        await child.wait()
        await self._sweep(child)
        asked = why in ("released", "closed", "nobody listens")
        why = why or self.fault or "the process that held the radio ended"
        self._child = self._reader = None
        self.facts = {}
        self.fault = "" if asked or planned else why
        if (metrics := self.service.metrics) and self._session_at:
            reason = {
                "released": "released",
                "closed": "released",
                "nobody listens": "idle",
                "the live service was stopped": "shutdown",
                "a planned recording needs the radio": "planned",
            }.get(why, "lost")
            metrics.session.record(
                time.monotonic() - self._session_at,
                {
                    **metrics.attrs(self.radio.label),
                    "radio.reason": "planned" if planned else reason,
                },
            )
            self._session_at = 0.0
        if self.recording:
            self._ended(self.recording, why)
        refused = Refused("planned" if planned else "fault", f"The radio was given up: {why}.")
        for future in (self._opened, *self._asked.values()):
            if future and not future.done():
                future.set_exception(refused)
                future.exception()  # nobody may be waiting for it
        self._tell(Message("released", {"reason": why, "planned": planned}))
        self._tell(None)

    def _heard(self, message: Message) -> None:
        head = message.head
        match message.kind:
            case "open":
                if metrics := self.service.metrics:
                    self._session_at = time.monotonic()
                    metrics.open.record(
                        self._session_at - self._opening_at, metrics.attrs(self.radio.label)
                    )
                self.info = head["info"]
                self.service.records.infos[self.radio.label] = RadioInfo.from_dict(self.info)
                if self._opened and not self._opened.done():
                    self._opened.set_result(None)
            case "tuned":
                self.facts = head
            case "meters":
                self.facts.update(head)
            case "reply":
                future = self._asked.get(head["to"])
                if future and not future.done():
                    if "refused" in head:
                        said = head["refused"]
                        future.set_exception(Refused("refused", f"{said[0].upper()}{said[1:]}."))
                    else:
                        future.set_result(head["answer"])
            case "began":
                if self.recording and self.recording.id == head["id"]:
                    self.recording.began = head["start"]
                    self.service.later(self.service.keep(self.recording))
            case "loss":
                if metrics := self.service.metrics:
                    metrics.lost.add(head["dropped"], metrics.attrs(self.radio.label))
            case "recorded":
                one = self.recording
                if one and one.id == head["id"]:
                    one.began = head["start"] or one.began
                    one.dropped, one.gaps = head["dropped"], head["gaps"]
                    self._ended(one, head["why"])
            case _:
                self._tell(message)

    def _ended(self, one: Recording, why: str) -> None:
        self.recording = None
        one.state, one.reason = records.SAVING, why
        self.service.later(self.service.save(one))

    # looked at all the time

    def _look(self) -> None:
        try:
            self.starts = [at for key in self.keys for at in lock.claims(key)]
        except OSError:
            self.starts = [0.0]  # better no live radio than a spoiled plan

    async def watch(self) -> None:
        now = time.monotonic()
        if (len(self.keys) != 1 and now - self._keys_at > 30) or not self._keys_at:
            self._keys_at = now
            self.keys = await asyncio.to_thread(lock.keys, self.radio)
        self._look()
        if self._child:
            # What a killed guard left can keep the pipe open, and the reader would wait for its end.
            await self._sweep(self._child)
        if self._child:
            if self.due:
                self._due_since = self._due_since or now
                if now - self._due_since > HANGS_S:
                    await self._kill("a planned recording needs the radio")
            elif (soon := self.next) and soon != self._warned:
                left = soon - time.time()
                if left <= self.service.config.live.warning_s:
                    self._warned = soon
                    self._tell(
                        Message("warning", {"seconds": round(left), **self.status()["warning"]})
                    )
            if self._queues or self._events or self.recording:
                self._used = now
            elif now - self._used > self.service.config.live.idle_s and not self._turn.locked():
                with suppress(Refused):
                    await self.release("nobody listens")
        if (one := self.recording) and now - self._room_at > ROOM_S:
            self._room_at = now
            why = await asyncio.to_thread(self.service.records.lacks_room, asdict(one), 0)
            if why:
                await self.stop(one, f"the disk is nearly full: {why}")
        status = self.status()
        if status != self._said[1] or now - self._said[0] > 5:
            self._said = (now, status)
            self._tell(Message("status", status))


class Service:
    def __init__(
        self,
        folder: Folder,
        config: Config,
        command: tuple[str, ...] = COMMAND,
        *,
        metrics: Metrics | None = None,
    ) -> None:
        self.metrics = metrics
        self.folder, self.config, self.command = folder, config, command
        self.stations = {radio.label: Station(self, radio) for radio in check(config)}
        self.records = Records(folder, config)
        self._lock = (folder.root / "live.lock").open("a")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self._lock.close()
            raise ConfigError("another live service already uses this data folder") from error
        self._saving = asyncio.Lock()
        self._publish = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._watchers: list[asyncio.Task[None]] = []

    def later(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def keep(self, one: Recording) -> None:
        async with self._saving:
            if one.state == records.RUNNING:
                with suppress(OSError):
                    await asyncio.to_thread(self.records.save, one)

    async def save(self, one: Recording) -> None:
        """Put a recording away. When that fails it is tried again, here or after a restart."""
        if self.metrics and one.state == records.SAVING:
            self.metrics.waiting(one)
        async with self._saving:
            if one.state != records.SAVING:
                return
            try:
                await asyncio.to_thread(self.records.finish, one)
                if self.metrics:
                    self.metrics.saved(one)
                if one.publish:
                    self._publish.set()
            except SAVE_ERRORS as error:
                if self.metrics:
                    self.metrics.errors.add(1, self.metrics.attrs(one.radio))
                one.state = records.SAVING
                if not isinstance(error, sqlite3.Error):
                    one.save_note = "Saving is delayed. The service will retry automatically."
                print(f"live: {one.id} is not put away yet: {error}", file=sys.stderr, flush=True)

    async def start(self) -> None:
        for one in self.records.unfinished():
            station = self.stations.get(one.radio)
            if station:  # its process may still be ending
                for key in await asyncio.to_thread(lock.keys, station.radio):
                    with suppress(OSError):
                        await asyncio.to_thread(lock.clear, key)
            one.state, one.reason = records.SAVING, one.reason or "the live service was restarted"
            await self.save(one)
        for path in self.records.left_behind():
            print(f"live: samples without a state file: {path.name}", file=sys.stderr, flush=True)
        # One for each radio, so that a slow one does not delay the look at the others.
        self._watchers = [asyncio.create_task(self._watch(s)) for s in self.stations.values()]
        self._watchers.append(asyncio.create_task(self._retry()))
        if os.environ.get("AIRSWEEPER_LIVE_DSN_FILE"):
            self._publish.set()
            self._watchers.append(asyncio.create_task(self._ingest()))

    async def _ingest(self) -> None:
        """Serialise decoding, not recording. A failed part must not block later parts."""
        while True:
            await self._publish.wait()
            self._publish.clear()
            retry = False
            for one in tuple(self.records.known.values()):
                if not one.publish or one.state not in (records.COMPLETE, records.PARTIAL):
                    continue
                for part in one.parts:
                    if part in one.published:
                        continue
                    try:
                        await self._load_part(one, part)
                    except (OSError, RuntimeError) as error:
                        retry = True
                        print(
                            f"live: import pending ({type(error).__name__})",
                            file=sys.stderr,
                            flush=True,
                        )
            if retry:
                await asyncio.sleep(RETRY_S)
                self._publish.set()

    async def _load_part(self, one: Recording, part: str) -> None:
        if not records.ID.fullmatch(part) or not (part == one.id or part.startswith(one.id + "-")):
            raise RuntimeError("unexpected live part")
        source = meta_path(self.folder.recordings, part)
        with TemporaryDirectory() as scratch:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "airsweeper.live.ingest",
                str(source.absolute()),
                str(Path(scratch) / "result"),
                str(one.hz),
                one.mode,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(max(60, one.seconds * 10)):
                    if await child.wait():
                        raise RuntimeError("live import failed")
            finally:
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.kill()
                    await child.wait()
        one.published.append(part)
        try:
            await asyncio.to_thread(self.records.save, one)
        except OSError:
            one.published.remove(part)
            raise

    async def _watch(self, station: Station) -> None:
        while True:
            try:
                await station.watch()
            except Exception as error:  # noqa: BLE001 - whatever goes wrong, a plan must still be seen
                print(f"live: {station.radio.label}: {error!r}", file=sys.stderr, flush=True)
            await asyncio.sleep(LOOK_S)

    async def _retry(self) -> None:
        while True:
            await asyncio.sleep(RETRY_S)
            for one in self.records.unfinished():
                await self.save(one)

    async def end(self) -> None:
        for watcher in self._watchers:
            watcher.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        await asyncio.gather(
            *(s.shut("the live service was stopped") for s in self.stations.values())
        )
        while self._tasks:
            await asyncio.gather(*self._tasks)
        self._lock.close()

    def station(self, label: str) -> Station:
        if label not in self.stations:
            raise Refused("not_found", "There is no such radio.", 404)
        return self.stations[label]

    def find(self, name: str) -> Recording:
        if name not in self.records.known:
            raise Refused("not_found", "There is no such recording.", 404)
        return self.records.known[name]

    async def stop(self, name: str) -> Recording:
        """Stop exactly this recording, wait until it is put away and say which it was."""
        one = self.find(name)
        if station := self.stations.get(one.radio):
            await station.stop(one, "stopped on request")
        limit = time.monotonic() + ANSWER_S
        while one.state in (records.RUNNING, records.SAVING) and time.monotonic() < limit:
            await asyncio.sleep(0.02)
        return one

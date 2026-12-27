"""One owner for each radio, shared by every program that opens one.

open_source() takes the lock, so no caller can forget it. A planned recording always wins. It leaves a claim, waits
a few seconds for a live user to let go, then stops the live process and goes on whatever happened. A live user
gets a radio only while nobody claims it, and must look at wanted() all the time.

Every lock is a flock, which the kernel drops with the process that holds it, so nothing is left behind after a crash.
A claim is a file of its own, locked before it gets its name. A live user holds the radio's one ".live" file.

The programs that a live user starts inherit that lock. So it is free only when all of them are gone, and it leads
to each of them, whoever started it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Self
from uuid import uuid4

from airsweeper.config import Radio
from airsweeper.sources.base import RadioInfo, SourceError

FOLDER = "AIRSWEEPER_LOCKS"
GRACE_S = 5.0  # that a planned recording waits for a live user, before it stops the live process
RELEASE_S = 2.0  # a live user lets go this long before a recording that was announced


class Refused(SourceError):
    """A live user cannot have this radio now."""


def folder() -> Path:
    if chosen := os.environ.get(FOLDER):
        return Path(chosen)
    # Every user of the machine must come to the same folder, so what they may write does not count here.
    shared = Path("/run/lock")
    return (shared if shared.is_dir() else Path("/tmp")) / "airsweeper"


def _make() -> Path:
    place = folder()
    if not place.is_dir():
        place.mkdir(parents=True, exist_ok=True)
        with suppress(PermissionError):
            place.chmod(0o1777)
    return place


def _open(path: Path) -> int:
    """Open a file that other users may have made. Never follows a link that somebody left there."""
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    while True:
        with suppress(FileNotFoundError):
            return os.open(path, flags)
        with suppress(FileExistsError):
            handle = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o666)
            os.fchmod(handle, 0o666)  # the umask would keep other users out
            return handle


def _write(handle: int, value: object) -> None:
    data = json.dumps(value).encode()
    os.pwrite(handle, data, 0)
    os.ftruncate(handle, len(data))


def _listed(driver: str) -> list[str]:
    from airsweeper.sources import airspy, rtlsdr, soapy

    ask = {"airspy": airspy.serials, "rtlsdr": rtlsdr.serials, "soapy": soapy.serials}
    try:
        return ask[driver]() if driver in ask else []
    except SourceError:
        return []


def _key(driver: str, serial: str) -> str:
    # The name of a lock says nothing about the serial number.
    return f"{driver}-{hashlib.sha256(f'{driver}:{serial}'.encode()).hexdigest()[:16]}"


def keys(radio: Radio) -> list[str]:
    """The locks of every radio that these settings can mean. More than one when they are not exact."""
    serial = radio.serial
    if radio.driver == "airspy" and serial:
        with suppress(ValueError):
            serial = f"{int(serial, 16):016x}"
        names = [serial]
    elif radio.driver == "synthetic" or (radio.driver == "soapy" and serial):
        names = [serial]
    else:  # rtl_sdr also takes a place in its list, or a part of a serial number
        found = _listed(radio.driver)
        names = [name for name in found if name == serial] or found
    return list(dict.fromkeys(_key(radio.driver, name) for name in names))


def claims(key: str) -> list[float]:
    """When each planned use of a radio starts, in seconds since 1970. The past means that it is in use."""
    found = []
    for path in folder().glob(f"{key}.plan-*"):
        try:
            handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            continue
        except OSError:
            found.append(0.0)  # it cannot be read, so assume the worst
            continue
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with suppress(OSError):
                path.unlink()  # its owner is gone
        except BlockingIOError:
            try:
                found.append(float(json.loads(os.read(handle, 4096))["starts"]))
            except ValueError, KeyError, TypeError:
                found.append(0.0)
        finally:
            os.close(handle)
    return found


def _due(key: str) -> bool:
    return any(starts <= time.time() + RELEASE_S for starts in claims(key))


def _claim(key: str, starts: float) -> tuple[int, Path]:
    place = _make()
    token = uuid4().hex
    temporary = place / f"new-{token}"
    handle = _open(temporary)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _write(handle, {"starts": starts})
        path = place / f"{key}.plan-{token}"
        temporary.rename(path)
    except BaseException:
        os.close(handle)
        temporary.unlink(missing_ok=True)
        raise
    return handle, path


def _alive(pid: int) -> list[object]:
    """What tells a process apart from a later one with the same number. Empty where that is not known."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return [os.readlink("/proc/self/ns/pid"), stat.rpartition(")")[2].split()[19]]
    except OSError, IndexError:
        return []


def _holder(handle: int) -> dict[str, object]:
    try:
        found = json.loads(os.pread(handle, 65536, 0))
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _free(handle: int) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    fcntl.flock(handle, fcntl.LOCK_UN)
    return True


def _numbers(folder: Path) -> list[int]:
    try:
        return [int(name) for name in os.listdir(folder) if name.isdigit()]
    except OSError:
        return []


def _over(pid: int, state: str) -> bool:
    # A process whose first thread has ended can still have others, and with them its radio.
    return state in "ZX" and len(_numbers(Path(f"/proc/{pid}/task"))) < 2


def below(top: int) -> list[int]:
    """Every process that this one started, and that they started, and so on. Empty without /proc."""
    children: dict[int, list[tuple[int, str]]] = {}
    for pid in _numbers(Path("/proc")):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        except OSError:
            continue
        state, parent = stat.rpartition(")")[2].split()[:2]
        children.setdefault(int(parent), []).append((pid, state))
    found, look = [], [top]
    while look:
        for pid, state in children.get(look.pop(), ()):
            look.append(pid)
            if not _over(pid, state):
                found.append(pid)
    return found


def _holders(handle: int, name: str) -> list[int]:
    """Every process that shares the live lock on this open file, as the kernel says. Empty without /proc."""
    ours, found = os.fstat(handle), []
    for pid in _numbers(Path("/proc")):
        for number in _numbers(Path(f"/proc/{pid}/fd")) if pid != os.getpid() else ():
            with suppress(OSError):
                file = Path(f"/proc/{pid}/fd/{number}")
                # by name first, because a look at a file on a lost network disk would never return
                if os.path.basename(os.readlink(file)) != name:
                    continue
                if not os.path.samestat(file.stat(), ours):
                    continue
                locks = Path(f"/proc/{pid}/fdinfo/{number}").read_text()
                if any("FLOCK" in line and "WRITE" in line for line in locks.splitlines()):
                    found.append(pid)
                    break
    return found


def kill(pids: Sequence[int]) -> None:
    for pid in pids:
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _kill_group(pid: int) -> None:
    """A process, and its group when it leads one."""
    with suppress(OSError):
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
    kill([pid])


def end(pid: int, seconds: float = 1.0) -> None:
    """Stop a guard (see airsweeper.live.guard) and all that is below it. The guard goes last, as it has the lock."""
    same, limit = _alive(pid), time.monotonic() + seconds
    while same and time.monotonic() < limit:
        if under := below(pid):
            kill(under)
        else:
            _kill_group(pid)
        time.sleep(0.03)
        if _alive(pid) != same or _ended(pid):
            return
    _kill_group(pid)


def _ended(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    except OSError:
        return True
    return _over(pid, stat.rpartition(")")[2].split()[0])


def _stop(handle: int, name: str) -> set[int]:
    """One attempt to stop whoever has the live lock. Returns who that was."""
    holder, stopped = _holder(handle), set()
    pid, same = holder.get("pid"), holder.get("same")
    if isinstance(pid, int) and pid > 1 and pid != os.getpid() and same and same == _alive(pid):
        stopped = {pid, *below(pid)}
        end(pid, 0.3)
    # Whatever is left has lost its guard, or the guard is one that cannot be told apart from another process.
    left = _holders(handle, name)
    kill(left)
    return stopped | set(left)


def clear(key: str, patience: float = GRACE_S, *, of: int | None = None) -> bool:
    """Wait until no live user has the radio. After that long, stop every process that has it.

    With "of", only what the guard with that number has left behind.
    """
    try:
        handle = os.open(folder() / f"{key}.live", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return True
    try:
        stopped: set[int] = set()
        for seconds, stop in ((patience, False), (1.0, True)):
            limit = time.monotonic() + seconds
            # A process that was stopped can lose the lock a moment before its radio, so its end counts too.
            while (
                not (free := _free(handle) and all(map(_ended, stopped)))
                and time.monotonic() < limit
            ):
                if of is not None and _holder(handle).get("pid") != of:
                    return True  # somebody else has it by now
                if stop:
                    stopped |= _stop(handle, f"{key}.live")
                time.sleep(0.02)
            if free:
                return True
        return False
    finally:
        os.close(handle)


class Planned:
    """A claim on a radio, for now or for later. Nothing that goes wrong here may stop the recording."""

    def __init__(self, radio: Radio, starts: float = 0.0) -> None:
        self._held: list[tuple[int, Path]] = []
        names = keys(radio)
        with suppress(OSError):
            if len(names) != 1:  # any of them may be the one that opens
                known = {path.stem for path in folder().glob(f"{radio.driver}-*.live")}
                names = sorted({*names, *known})
        for name in names:
            try:
                self._held.append(_claim(name, starts))
            except OSError as error:
                print(
                    f"{radio.label}: going on without the radio lock: {error.strerror}",
                    file=sys.stderr,
                )
        if starts > time.time():
            return
        for name in names:
            try:
                if not clear(name):
                    print(f"{radio.label}: a live user did not let go", file=sys.stderr)
            except OSError:
                continue  # the driver has the last word

    def close(self) -> None:
        while self._held:
            handle, path = self._held.pop()
            with suppress(OSError):
                path.unlink()
            os.close(handle)


class Live:
    """A radio that a live user holds until somebody plans to use it. Raises Refused in every doubtful case."""

    def __init__(self, radio: Radio) -> None:
        names = keys(radio)
        if len(names) != 1:
            raise Refused(
                "give this radio its exact serial number in the settings"
                if names
                else "this radio is not plugged in"
            )
        self.key = names[0]
        self._owner: dict[str, object] = {"pid": os.getpid(), "same": _alive(os.getpid())}
        try:
            _make()
            self.handle = _open(folder() / f"{self.key}.live")
        except OSError as error:
            raise Refused(f"the radio lock cannot be used: {error.strerror}") from error
        try:
            self._take()
        except BaseException:
            os.close(self.handle)
            raise

    @classmethod
    def inherited(cls, key: str, handle: int) -> Self:
        """The lock that the parent process took and still has. The parent stays its owner."""
        held = cls.__new__(cls)
        held.key, held.handle = key, handle
        said = _holder(handle)
        held._owner = {name: said.get(name) for name in ("pid", "same")}
        return held

    def _take(self) -> None:
        limit = time.monotonic() + 0.5  # somebody may be looking at it
        while True:
            try:
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() > limit:
                    raise Refused("another live service has this radio") from error
                time.sleep(0.02)
            except OSError as error:
                raise Refused(f"the radio lock cannot be used: {error.strerror}") from error
        try:
            # Looked at after taking the lock. A plan does it the other way round, so one of the two sees the other.
            if _due(self.key):
                raise Refused("a planned recording has this radio")
            self._say(None)
        except OSError as error:
            raise Refused(f"the radio lock cannot be used: {error.strerror}") from error

    def _say(self, info: RadioInfo | None) -> None:
        _write(self.handle, self._owner | {"info": asdict(info) if info else None})

    def publish(self, info: RadioInfo) -> None:
        """Say what the radio can do, so that a plan for another radio need not open this one."""
        self._say(info)

    def wanted(self) -> bool:
        """Whether the radio must be given up now."""
        try:
            return _due(self.key)
        except OSError:
            return True

    def close(self) -> None:
        os.close(self.handle)


def published(radio: Radio) -> RadioInfo | None:
    """What a live user says about the radio that it holds."""
    names = keys(radio)
    if len(names) != 1:
        return None
    try:
        handle = os.open(folder() / f"{names[0]}.live", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        limit = time.monotonic() + 2  # it may be opening the radio
        while not _free(handle):
            info = _holder(handle).get("info")
            if isinstance(info, dict):
                try:
                    known = {str(name): value for name, value in info.items()}
                    known |= {name: tuple(known[name]) for name in ("rates", "gains")}
                    return RadioInfo(**known)
                except TypeError, KeyError:
                    return None
            if time.monotonic() > limit:
                break
            time.sleep(0.02)
        return None
    finally:
        os.close(handle)


def wait(radios: Sequence[Radio], at: float) -> None:
    """Announce a planned use, so that live users are warned, and return when it is time."""
    announced = [Planned(radio, at) for radio in radios]
    try:
        while (left := at - time.time()) > 0:
            time.sleep(min(left, 1.0))
    finally:
        for one in announced:
            one.close()

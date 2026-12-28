"""One owner for each radio, shared by every program that opens one.

open_source() takes the lock, so no caller can forget it. A planned recording always wins. It leaves a claim, waits
a few seconds for a live user to let go, then stops the live process and goes on whatever happened. A live user
gets a radio only while nobody claims it, and must look at wanted() all the time.

Every lock is a flock, which the kernel drops with the process that holds it, so nothing is left behind after a crash.
A claim is a file of its own, locked before it gets its name. A live user holds the radio's one ".live" file.
Plans announce independently, but only the holder of the radio's ".planned" lock may start.

The programs that a live user starts inherit that lock. So it is free only when all of them are gone, and the kernel
can say which they are, whoever started them.

What a lock file says is only a hint for messages. A process is stopped when the kernel shows that it shares the lock,
through a file that it could write and that belongs to its own user. Only the owner can write a lock file, so nobody
can bring about the end of somebody else's process. Where this cannot be shown, a plan says so and stops nothing.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import sys
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import ExitStack, contextmanager, suppress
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
    """The caller cannot have this radio now."""


class Busy(Refused):
    """Another plan holds the radio and may be publishing its capabilities."""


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
            handle = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            os.fchmod(handle, 0o644)  # the umask would keep other users from reading it
            return handle


def _look_at(path: Path) -> int:
    """Open a file of any user to read it, which is enough to see whether it is locked. Never waits."""
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)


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
    elif radio.driver in {"airspyhf", "hydrasdr"}:
        # Reserve the whole family, including a caller selecting the first device.
        names = ["native"]
    elif radio.driver == "ka9q":
        names = [f"{radio.ka9q_group}:{radio.ka9q_port}:{radio.ka9q_ssrc}"]
    elif radio.driver == "sdrplay":
        # The proprietary service belongs to the child alone. Even enumerating
        # it here would let a blocked service stall the parent.
        names = ["service"]
    elif radio.driver == "soapy" and radio.soapy_driver not in (None, "bladerf"):
        # A module may identify a device by a path rather than a serial. Do not
        # probe another module or use a different lock for another RX channel.
        from airsweeper.sources.soapy import devices

        choices = devices(
            soapy_driver=radio.soapy_driver,
            allowed_drivers=radio.allowed_drivers,
            device_args=radio.device_args,
        )
        names = [
            item.get("serial") or f"module:{radio.soapy_driver}"
            for item in choices
            if not serial or item.get("serial") == serial
        ]
    elif radio.driver == "synthetic" or (radio.driver == "soapy" and serial):
        names = [serial]
    else:
        names = _listed(radio.driver)
        if radio.driver == "rtlsdr" and serial:
            # rtl_sdr accepts a prefix or suffix as well as an exact serial.
            if serial in names:
                names = [serial]
            else:
                names = [name for name in names if name.startswith(serial) or name.endswith(serial)]
    return list(dict.fromkeys(_key(radio.driver, name) for name in names))


def claims(key: str) -> list[float]:
    """When each planned use of a radio starts, in seconds since 1970. The past means that it is in use."""
    found = []
    for path in folder().glob(f"{key}.plan-*"):
        try:
            handle = _look_at(path)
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


def _holder(handle: int) -> dict[str, object]:
    try:
        found = json.loads(os.pread(handle, 65536, 0))
    except ValueError, OSError, RecursionError:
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


def _stat(pid: int) -> tuple[str, int]:
    """The state of a process and the number of its parent."""
    text = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    state, parent = text.rpartition(")")[2].split()[:2]
    # A process whose first thread has ended can still have others, and with them its radio.
    over = state in "ZX" and len(_numbers(Path(f"/proc/{pid}/task"))) < 2
    return "" if over else state, int(parent)


def _ended(pid: int) -> bool:
    try:
        return not _stat(pid)[0]
    except OSError, ValueError:
        return True


def _below(top: int) -> list[int]:
    """Every process that this one started, and that they started, and so on. Empty without /proc."""
    children: dict[int, list[tuple[int, str]]] = {}
    for pid in _numbers(Path("/proc")):
        with suppress(OSError, ValueError):
            state, parent = _stat(pid)
            children.setdefault(parent, []).append((pid, state))
    found, look = [], [top]
    while look:
        for pid, state in children.get(look.pop(), ()):
            look.append(pid)
            if state:
                found.append(pid)
    return found


def _is_below(pid: int, top: int) -> bool:
    with suppress(OSError, ValueError):
        while pid > 1:
            pid = _stat(pid)[1]
            if pid == top:
                return True
    return False


def _ours(pid: int) -> bool:
    """Whether this is a child of this process that nobody waited for yet, so that its number is still its own."""
    try:
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except OSError:
        return False
    return True


def _taker(pid: int, name: str, ours: os.stat_result) -> int | None:
    """Who took the live lock that this process shares, as the kernel says. None when that shows no share."""
    with suppress(OSError):
        if Path(f"/proc/{pid}").stat().st_uid != ours.st_uid:
            return None
    for number in _numbers(Path(f"/proc/{pid}/fd")):
        with suppress(OSError):
            file = Path(f"/proc/{pid}/fd/{number}")
            # by name first, because a look at a file on a lost network disk would never return
            if os.path.basename(os.readlink(file)) != name:
                continue
            if not os.path.samestat(file.stat(), ours):
                continue
            taker, writes = None, False
            for line in Path(f"/proc/{pid}/fdinfo/{number}").read_text().splitlines():
                match line.split():
                    case ["flags:", flags]:
                        writes = int(flags, 8) & 3 == os.O_RDWR
                    case ["lock:", _, "FLOCK", _, "WRITE", who, *_]:
                        taker = int(who)
            # Whoever can only read the file can lock it too, and can hand it to a process of somebody else.
            if writes and taker is not None:
                return taker
    return None


def _kill(pids: Iterable[int], still: Callable[[int], bool]) -> None:
    """Stop each process that passes this test at the last moment, and never a later one with the same number."""
    for pid in pids:
        grip = None
        try:
            if hasattr(os, "pidfd_open"):
                grip = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        except OSError:
            pass  # a container can forbid it
        try:
            if still(pid):
                with suppress(OSError):
                    if grip is None:
                        os.kill(pid, signal.SIGKILL)
                    else:
                        signal.pidfd_send_signal(grip, signal.SIGKILL)
        finally:
            if grip is not None:
                os.close(grip)


def stop_below() -> None:
    """Stop every process below this one."""
    top = os.getpid()
    _kill(_below(top), lambda pid: _is_below(pid, top))


def _end_one(pid: int) -> None:
    if not _numbers(Path("/proc")):  # then only its group leads to what is below it
        with suppress(OSError):
            if _ours(pid) and os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
    _kill([pid], _ours)


def end(pid: int, seconds: float = 1.0) -> None:
    """Stop a guard (see airsweeper.live.guard) that this process started, and all that is below it.

    The guard goes last, as it has the lock.
    """
    limit = time.monotonic() + seconds
    while _ours(pid) and not _ended(pid) and time.monotonic() < limit:
        if under := _below(pid):
            _kill(under, lambda one: _ours(pid) and _is_below(one, pid))
        else:
            _end_one(pid)
        time.sleep(0.03)
    _end_one(pid)


def _stop(handle: int, name: str, of: int | None, *, guard: bool) -> set[int]:
    """Stop those who have the live lock. Returns who that was.

    Who took the lock is the guard. It is left out at first, because it stops what is below it and then goes by itself.
    """
    ours, found = os.fstat(handle), {}
    for pid in _numbers(Path("/proc")):
        if pid != os.getpid() and (taker := _taker(pid, name, ours)) is not None:
            found[pid] = taker
    # The kernel says 0 for a taker that is gone, or still its number.
    chosen = {
        pid
        for pid, taker in found.items()
        if (guard or pid != taker) and (of is None or taker in (0, of))
    }
    _kill(chosen, lambda pid: _taker(pid, name, ours) is not None)
    return chosen


def clear(key: str, patience: float = GRACE_S, *, of: int | None = None) -> bool:
    """Wait until no live user has the radio. After that long, stop every process that is shown to have it.

    With "of", only what the guard with that number, which is gone, has left behind.
    """
    name = f"{key}.live"
    try:
        handle = _look_at(folder() / name)
    except FileNotFoundError:
        return True
    try:
        stopped: set[int] = set()
        for seconds, stop, guard in (
            (patience, False, False),
            (0.3, True, False),
            (1.0, True, True),
        ):
            limit = time.monotonic() + seconds
            # A process that was stopped can lose the lock a moment before its radio, so its end counts too.
            while (
                not (free := _free(handle) and all(map(_ended, stopped)))
                and time.monotonic() < limit
            ):
                if stop:
                    now = _stop(handle, name, of, guard=guard)
                    if of is not None and not now and all(map(_ended, stopped)):
                        return True  # somebody else has it by now
                    stopped |= now
                time.sleep(0.02)
            if free:
                return True
        return False
    finally:
        os.close(handle)


def _suspect(key: str) -> str:
    """Who may have the radio, for a message."""
    try:
        handle = _look_at(folder() / f"{key}.live")
    except OSError:
        return ""
    try:
        pid = _holder(handle).get("pid")
    finally:
        os.close(handle)
    return f". It may be process {pid}, as the lock file says" if isinstance(pid, int) else ""


INHERITED = "AIRSWEEPER_PLAN_FDS"


def inherited_guards() -> list[int]:
    """Read the supervisor's descriptors once, only in its recorder."""
    passed = os.environ.pop(INHERITED, "")
    return [int(fd) for fd in passed.split(",") if fd.isdecimal() and len(fd) <= 10]


def _reserve(key: str, inherited: Sequence[int]) -> int:
    # Never unlink this file. A second opener must always compete on the same inode.
    path = _make() / f"{key}.planned"
    try:
        handle = _look_at(path)
    except FileNotFoundError:
        try:
            handle = _open(path)
        except PermissionError:
            handle = _look_at(path)  # another user may just have made it
    try:
        for other in inherited:
            with suppress(OSError, OverflowError):
                if other != handle and os.path.samestat(os.fstat(handle), os.fstat(other)):
                    os.dup2(other, handle, inheritable=False)
                    break
        # Even an inherited descriptor must take the lock. flock recognises the same open file.
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        os.close(handle)
        raise Busy("another planned recording has this radio") from error
    except BaseException:
        os.close(handle)
        raise
    return handle


class Planned:
    """Announce a recording and exclude other plans once it is due."""

    def __init__(self, radio: Radio, starts: float = 0.0, *, inherited: Sequence[int] = ()) -> None:
        self._held: list[tuple[int, Path]] = []
        self.guards: list[int] = []
        names = keys(radio)
        if radio.driver == "rtlsdr" and radio.serial and not names:
            raise Refused("this radio is not plugged in")
        with suppress(OSError):
            if len(names) != 1:  # any of them may be the one that opens
                known = {path.stem for path in folder().glob(f"{radio.driver}-*.live")}
                names = sorted({*names, *known})
        self._names = names
        self._starts = starts
        try:
            for name in names:
                try:
                    self._held.append(_claim(name, starts))
                except OSError as error:
                    self._warn(radio, error)
            if starts <= time.time():
                self.start(radio, inherited)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _warn(radio: Radio, error: OSError) -> None:
        print(f"{radio.label}: going on without the radio lock: {error.strerror}", file=sys.stderr)

    def start(self, radio: Radio, inherited: Sequence[int] = ()) -> None:
        """Take all the plan locks before displacing any live users."""
        if self.guards:
            return
        for name in self._names:
            try:
                self.guards.append(_reserve(name, inherited))
            except OSError as error:
                self._warn(radio, error)
        for name in self._names:
            try:
                if not clear(name):
                    print(
                        f"{radio.label}: a live user did not let go{_suspect(name)}",
                        file=sys.stderr,
                    )
            except OSError:
                continue  # the driver has the last word

    def publish(self, info: RadioInfo) -> None:
        """Let independent recorders plan around this radio without opening it."""
        if len(self._names) == 1 and self.guards and self._held:
            handle, _ = self._held[0]
            with suppress(OSError):  # failure to share must not stop this recording
                _write(handle, {"starts": self._starts, "info": asdict(info)})

    def pass_fds(self) -> tuple[int, ...]:
        """Keep both claims and exclusion alive even if the supervisor dies during spawn."""
        return (*self.guards, *(handle for handle, _ in self._held))

    def close(self) -> None:
        while self._held:
            handle, path = self._held.pop()
            with suppress(OSError):
                path.unlink()
            os.close(handle)
        while self.guards:
            os.close(self.guards.pop())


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
        self._owner = os.getpid()
        try:
            _make()
            path = folder() / f"{self.key}.live"
            self.handle = _open(path)
        except OSError as error:
            raise Refused(f"the radio lock cannot be used: {error.strerror}") from error
        try:
            if os.fstat(self.handle).st_uid != os.geteuid():
                raise Refused(f"the radio lock belongs to another user: {path}")
            os.fchmod(self.handle, 0o644)  # an earlier version let every user write it
            self._take()
        except BaseException:
            os.close(self.handle)
            raise

    @classmethod
    def inherited(cls, key: str, handle: int) -> Self:
        """The lock that the parent process took and still has. The parent stays its owner."""
        held = cls.__new__(cls)
        held.key, held.handle = key, handle
        held._owner = os.getppid()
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
        _write(self.handle, {"pid": self._owner, "info": asdict(info) if info else None})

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


def published(radio: Radio, *, recording: bool = False) -> RadioInfo | None:
    """What the current holder says. A future announcement has no capabilities."""
    names = keys(radio)
    if len(names) != 1:
        return None
    if recording:
        for path in folder().glob(f"{names[0]}.plan-*"):
            if info := _published(path, wait=False):
                return info
    return _published(folder() / f"{names[0]}.live", wait=True)


def _published(path: Path, *, wait: bool) -> RadioInfo | None:
    try:
        handle = _look_at(path)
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
            if not wait or time.monotonic() > limit:
                break
            time.sleep(0.02)
        return None
    finally:
        os.close(handle)


@contextmanager
def wait(radios: Sequence[Radio], at: float) -> Generator[dict[str, Planned]]:
    """Warn live users, then hold the radios through discovery and recorder startup."""
    with ExitStack() as stack:
        announced = {}
        for radio in radios:
            plan = Planned(radio, at)
            stack.callback(plan.close)
            announced[radio.label] = plan
        while (left := at - time.time()) > 0:
            time.sleep(min(left, 1.0))
        for radio in radios:
            announced[radio.label].start(radio)
        yield announced

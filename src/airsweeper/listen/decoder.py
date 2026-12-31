"""Process boundary for offline readers. No decoder log leaves its private directory."""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from selectors import EVENT_READ, DefaultSelector
from signal import SIGKILL
from tempfile import TemporaryDirectory
from typing import Literal, Protocol

import numpy as np
from scipy import signal

from airsweeper import diagnostics
from airsweeper.listen import frames as speech
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.positions import Fix, checked
from airsweeper.listen.sync import Transmission

FLAGS = {
    "dmr": "s",
    "dpmr": "m",
    "nxdn48": "i",
    "nxdn96": "n",
    "p25-1": "1",
    "p25-2": "2",
    "ysf": "y",
    "dstar": "d",
    "m17": "z",
    "x2-tdma": "x",
}


@dataclass(frozen=True)
class Call:
    wav: Path | None
    sample: int
    seconds: float
    slot: int | None = None
    talkgroup: str = ""
    source: str = ""
    code: str = ""
    encrypted: bool | None = None
    headers: int | None = None
    basis: str = "onset"
    frames: bytes = field(default=b"", repr=False)
    burst: bool = False  # an indication in one burst, which has no speech and belongs to no call
    voice_runs: tuple[tuple[int, int], ...] = ()  # observed DMR intervals on the channel clock
    reported_zero: bool = False  # a checked colour replaced the decoder's zero
    signalled: int | None = None  # first of the repeated headers before the voice


class Decoder(Protocol):
    rate: int
    input: Literal["fm", "iq"]

    def command(self, mode: str, path: Path) -> list[str]: ...
    def read(self, folder: Path, tx: Transmission) -> tuple[list[Call], list[Fix]]: ...


# Set limits in a fresh interpreter, not a preexec_fn in a threaded worker.
_LAUNCH = """
import os, resource, sys

def bound(kind, maximum):
    soft, hard = resource.getrlimit(kind)
    cap = min(x for x in (soft, hard, maximum) if x != resource.RLIM_INFINITY)
    resource.setrlimit(kind, (cap, cap))

bound(resource.RLIMIT_CORE, 0)
bound(resource.RLIMIT_AS, int(sys.argv[2]) * 1024**3)
bound(resource.RLIMIT_CPU, int(sys.argv[1]))
os.execvp(sys.argv[3], sys.argv[3:])
"""


def launcher(command: list[str], cpu: float, *, memory_gib: int = 4) -> list[str]:
    """Apply a job's CPU and address space budgets before starting the requested tool."""
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        _LAUNCH,
        str(math.ceil(cpu)),
        str(memory_gib),
        *command,
    ]


def stop_group(pid: int) -> None:
    """Stop the session leader and any helpers still holding the job's pipes."""
    with suppress(ProcessLookupError):
        os.killpg(pid, SIGKILL)


class OutputRejected(subprocess.SubprocessError):
    """A tool reported a known fatal error before it stopped."""


def _watch_output(child, command, timeout, marker):
    """Drain both pipes, stopping at a fatal marker without exposing its log line."""
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    with DefaultSelector() as selector:
        selector.register(child.stdout, EVENT_READ, stdout)
        selector.register(child.stderr, EVENT_READ, stderr)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := selector.select(remaining)):
                raise subprocess.TimeoutExpired(command, timeout)
            for key, _ in ready:
                part = os.read(key.fd, 65536)
                if not part:
                    selector.unregister(key.fd)
                    continue
                output = key.data
                start = max(0, len(output) - len(marker) + 1)
                output.extend(part)
                if output.find(marker, start) != -1:
                    raise OutputRejected
    child.wait(timeout=max(0, deadline - time.monotonic()))
    return bytes(stdout), bytes(stderr)


def _execute(command, *, timeout, input, memory_gib=4, fatal_output=b"", **kwargs):
    launch = launcher(command, timeout, memory_gib=memory_gib)
    with subprocess.Popen(launch, start_new_session=True, **kwargs) as child:
        try:
            if fatal_output:
                stdout, stderr = _watch_output(child, command, timeout, fatal_output)
            else:
                stdout, stderr = child.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise subprocess.TimeoutExpired(command, timeout) from error
        finally:
            # Signal before the context manager reaps the leader, including on interruption.
            if child.returncode is None:
                stop_group(child.pid)
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command)
        return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)


def run_program(
    command: list[str], *, timeout: float, cwd, env, input=None, restarted=False, **kwargs
):
    """Time the requested tool, including start-up, and own its process group."""
    job = diagnostics.reader_job.get()
    if job is None and (active := diagnostics.current()):
        job = active.job
    began = time.monotonic()
    code = None
    try:
        result = _execute(command, timeout=timeout, cwd=cwd, env=env, input=input, **kwargs)
        code = result.returncode
        return result
    except subprocess.CalledProcessError as error:
        code = error.returncode
        raise
    finally:
        if job is not None:
            job.child(command[0], time.monotonic() - began, code, restarted=restarted)


def capture(
    command,
    *,
    timeout,
    cwd=None,
    input=None,
    restarted=False,
    memory_gib=4,
    fatal_output=b"",
    **settings,
):
    """Collect private reader output; a fatal marker is supported for tools without piped input."""
    if fatal_output and input is not None:
        raise ValueError("fatal output monitoring requires no piped input")
    with TemporaryDirectory() if cwd is None else nullcontext(cwd) as folder:
        return run_program(
            command,
            timeout=timeout,
            cwd=folder,
            env=diagnostics.decoder_env(HOME=str(Path(folder).absolute()), **settings),
            input=input,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            restarted=restarted,
            memory_gib=memory_gib,
            fatal_output=fatal_output,
        )


def run(command: list[str], folder: Path, seconds: float) -> None:
    """Use the caller's private scratch folder for files, HOME and XDG configuration.

    Only PATH and the optional legacy FME vocoder selection come from the parent.
    """
    # Decoder diagnostics may contain content. Never include them in errors.
    program = Path(command[0]).name
    home = str(folder.absolute())
    env = diagnostics.decoder_env(
        vocoder=program in ("dsd-fme", "dsd-fme-neo"), HOME=home, XDG_CONFIG_HOME=home
    )
    try:
        with (folder / "diagnostics").open("wb") as log:
            run_program(
                command,
                cwd=folder,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=max(30, seconds * 4),
            )
    except subprocess.CalledProcessError as error:
        raise ValueError(f"{command[0]} exited with status {error.returncode}") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{command[0]} timed out") from error


def _discriminator(data: IQ, rate: int, mode: str) -> Iterator[bytes]:
    # As in the sync bank, estimate the carrier from the power-weighted phase
    # step. Do not chase traffic beyond half a 6.25 kHz tuning step.
    limit = 2 * np.pi * 3125 / rate
    turn = float(np.angle(np.vdot(data[:-1], data[1:])))
    turn = max(-limit, min(limit, turn))
    half = 3125 if mode in ("dpmr", "nxdn48") else 6250
    guard = 64
    taps = signal.firwin(2 * guard + 1, half, fs=rate)
    # Shift the filter to the carrier, then remove its phase step at the
    # discriminator. Overlap both shoulders so block edges cost no samples.
    band = (taps * np.exp(1j * turn * np.arange(-guard, guard + 1))).astype(np.complex64)
    correction = np.complex64(np.exp(-1j * turn))
    block = rate * 10
    for first in range(0, data.size - 1, block):
        left = max(0, first - guard)
        stop = min(first + block + 1, data.size)
        filtered = np.convolve(data[left : stop + guard], band, "full")
        part = filtered[first - left + guard : stop - left + guard]
        fm = np.angle(part[1:] * part[:-1].conj() * correction)
        # Four counts per Hz leaves headroom for peaks up to about 8 kHz.
        yield np.clip(fm * (rate * 2 / np.pi), -32767, 32767).astype("<i2").tobytes()


def decode(
    decoder: Decoder, folder: Path, tx: Transmission, iq: IQ, dmr_rows=None
) -> tuple[list[Call], list[Fix]]:
    if tx.encrypted and tx.mode != "dmr":
        return [Call(None, tx.onset, (tx.stop - tx.onset) / RATE, encrypted=True)], []
    data = iq[tx.first : tx.stop]
    if decoder.rate != RATE:
        data = signal.resample_poly(data, decoder.rate, RATE)
    if decoder.input == "iq":
        name = Path("input.iq")
        data.astype("<c8").tofile(folder / name)
    else:
        name = Path("input.wav")
        with wave.open(str(folder / name), "wb") as out:
            out.setparams((1, 2, decoder.rate, 0, "NONE", ""))
            # Supply a lead-in for sync acquisition even when the cut begins inside a call.
            out.writeframesraw(bytes(decoder.rate // 5))
            for pcm in _discriminator(data, decoder.rate, tx.mode):
                out.writeframesraw(pcm)
            out.writeframes(bytes(decoder.rate))
    seconds = data.size / decoder.rate
    if isinstance(decoder, Dsd) and tx.mode != "m17":
        (folder / ".voice").mkdir(mode=0o700)
    if tx.mode == "ysf" and isinstance(decoder, Dsd) and (neo := shutil.which("dsd-neo")):
        # Neo retains short Fusion fragments lost by FME. Its command must not
        # go through the resident FME pool, which ignores the executable name.
        (folder / "calls").mkdir()
        run(
            [
                str(Path(neo).absolute()),
                "-J",
                "events",
                "-o",
                "null",
                "-fy",
                "-Z",
                "-7",
                "./calls",
                "-P",
                "-i",
                str(name),
            ],
            folder,
            seconds,
        )
    else:
        execute = getattr(decoder, "execute", run)
        command = decoder.command(tx.mode, name)
        try:
            execute(command, folder, seconds)
        except ValueError as error:
            if (
                tx.mode != "dmr"
                or not isinstance(decoder, Dsd)
                or not isinstance(error.__cause__, (subprocess.TimeoutExpired, TimeoutError))
            ):
                raise
            # A killed reader can leave partial WAVs, events and voice records.
            # Share only the input with one fresh attempt inside the caller's scratch folder.
            retry = folder / "retry"
            retry.mkdir(mode=0o700)
            (retry / ".voice").mkdir(mode=0o700)
            os.link(folder / name, retry / name)
            folder = retry
            execute(command, folder, seconds)
    calls, fixes = decoder.read(folder, tx)
    if isinstance(decoder, Dsd) and (fixes or (calls and tx.mode == "dmr")):
        return _locate(tx, iq, calls, fixes, dmr_rows)
    return calls, fixes


def _locate(
    tx: Transmission, iq: IQ, calls: list[Call], fixes: list[Fix], dmr_rows=None
) -> tuple[list[Call], list[Fix]]:
    """Use checked frames on the recording clock. DSD logs carry no sample offsets."""
    from airsweeper import listen_dmr
    from airsweeper.listen import dstar, fusion, m17

    samples: dict[tuple[float, float], list[int]] = defaultdict(list)
    headers = defaultdict(list)
    part = iq[tx.first : tx.stop]
    if tx.mode == "dmr":
        if dmr_rows is None:
            dmr_rows = listen_dmr.read(part, RATE)[0]
        frames = ((round(delay * RATE), data) for delay, check, data in dmr_rows if check)
    elif fixes and tx.mode in ("dstar", "ysf", "m17"):
        frames = {"dstar": dstar.frames, "ysf": fusion.frames, "m17": m17.frames}[tx.mode](part)
    else:
        return calls, fixes
    for offset, fields in frames:
        at = tx.first + offset
        if "latitude" in fields and fields.get("type") != "nmea":
            samples[fields["latitude"], fields["longitude"]].append(at)
        if fields.get("type") == "voice link header" and not fields.get("protected"):
            pair = str(fields["source"]), str(fields["destination"])
            headers[pair].append((at, fields))
    timed = []
    for call in calls:
        candidate = listen_dmr.corroborate(call, dmr_rows) if tx.mode == "dmr" else call
        if candidate is None:
            timed.append(call)
            continue
        pair = call.source, call.talkgroup
        starts = []
        first = None
        previous = -RATE
        for at, fields in headers.get(pair, []):
            # An embedded link can corroborate a late entry, but its first
            # successful check can be several frames after the first sync.
            if candidate.reported_zero and (
                fields.get("kind") == "voice" or fields.get("slot") != call.slot
            ):
                continue
            if not listen_dmr.matches_identity(candidate, fields):
                continue
            # Some mobiles repeat the header for half a second before burst A.
            # The voice follows the last one.
            repeat = (
                starts
                and starts[-1] == previous
                and fields.get("kind") == "data"
                and at - previous <= RATE // 5
            )
            if repeat:
                starts[-1] = at
            elif at - previous > RATE // 2:
                starts.append(at)
                first = at if first is None else first
            previous = at
        if (
            len(starts) == 1
            and not call.encrypted
            and sum((c.source, c.talkgroup) == pair for c in calls) == 1
        ):
            call = replace(candidate, sample=starts[0], basis="link", signalled=first)
        timed.append(call)
    if tx.mode == "dmr":
        timed = listen_dmr.locate_voice(timed, dmr_rows, tx)
    placed = []
    for fix in fixes:
        offsets = samples.get((fix.latitude, fix.longitude), [])
        if offsets:
            placed.extend(replace(fix, sample=s - tx.onset) for s in offsets)
        else:
            placed.append(replace(fix, window=(tx.stop - tx.onset) / RATE))
    return timed, placed


def _id(value: str) -> str:
    clean = re.sub("[^A-Za-z0-9_-]", "_", value).strip("_-")[:40]
    return str(int(clean)) if clean.isdecimal() else clean


def _length(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


ENCRYPTED_EVENT = re.compile(r"(?:^|;)\s*ENC;")
EVENT_SLOT = re.compile(r";\s*Slot ([12]);\s*$")
PAIR = re.compile(r"TGT[:=] *([^; ]+).*?SRC[:=] *([^; ]+)")
CODE = re.compile(r"\b(CC|CAN|NAC|RAN): *([0-9A-F]+)")
SLOT = re.compile(r"\b(SLOT|VCH) ([012])(?: -)? TG[T]?[:=] *(\d+);? SRC[:=]? *(\d+)")
WAV = re.compile(r"_TGT_(.+?)_SRC_(.+)\.wav$")


class Dsd:
    """dsd-fme audio_work, per-call mono WAVs. -V only controls playback, not the WAV writer."""

    rate = RATE
    input: Literal["fm", "iq"] = "fm"

    @staticmethod
    def program(mode: str) -> str:
        if mode == "ysf" and shutil.which("dsd-neo"):
            return "dsd-neo"
        if mode != "m17" and shutil.which("dsd-fme-neo"):
            return "dsd-fme-neo"
        return "dsd-fme"

    def command(self, mode: str, path: Path) -> list[str]:
        return [
            self.program(mode),
            "-f" + FLAGS[mode],
            "-i",
            str(path),
            "-o",
            "null",
            "-7",
            "calls",
            "-P",
            "-J",
            "events",
            "-Z",
        ]

    def read(self, folder: Path, tx: Transmission) -> tuple[list[Call], list[Fix]]:
        log = re.sub(r"\x1b\[[0-9;]*m", "", (folder / "diagnostics").read_text(errors="replace"))
        events = (folder / "events").read_text(errors="replace")
        slots: dict[tuple[str, str], deque[int]] = defaultdict(deque)
        headers: dict[tuple[str, str], int] = defaultdict(int)
        encrypted = set()
        codes = {}
        dmr_events = defaultdict(set)
        for line in log.splitlines():
            if slot := SLOT.search(line):
                pair = (_id(slot[3]), _id(slot[4]))
                headers[pair] += 1
                number = int(slot[2]) + (slot[1] == "VCH")
                # DMR repeats the header during a call. A return to the same
                # slot after the other slot is a new turn for this pair.
                turns = slots[pair]
                if tx.mode == "dmr":
                    if not turns or turns[-1] != number:
                        turns.append(number)
                elif number not in turns:
                    turns.append(number)
        for line in events.splitlines():
            if match := PAIR.search(line):
                pair = (_id(match[1]), _id(match[2]))
                code = CODE.search(line)
                label = code[1] + " " + code[2] if code else ""
                event_slot = 0
                if tx.mode == "dmr":
                    if suffix := EVENT_SLOT.search(line):
                        event_slot = int(suffix[1])
                    dmr_events[pair].add((event_slot, label))
                elif label:
                    codes[pair] = label
                if ENCRYPTED_EVENT.search(line):
                    encrypted.add((pair, event_slot, label if tx.mode == "dmr" else ""))
        # Free-form diagnostics can mention a damaged frame or a different
        # slot. Only a per-call decoder event can identify the affected WAV.
        indication = None if tx.mode == "dmr" else tx.encrypted
        calls = []
        wave_indices = defaultdict(list)
        elapsed: dict[int | None, float] = defaultdict(float)
        files = sorted((folder / "calls").glob("*.wav"), key=speech.order)
        for wav in files:
            seconds = _length(wav)
            if seconds <= 0:
                continue
            name = WAV.search(wav.name)
            pair = (_id(name[1]), _id(name[2])) if name else ("", "")
            slot = slots[pair][0] if slots[pair] else None
            if len(slots[pair]) > 1:
                slots[pair].popleft()
            wave_code = codes.get(pair, "")
            if tx.mode == "dmr":
                hints = dmr_events[pair]
                numbers = {number for number, _ in hints if number}
                if not slot and len(numbers) == 1:
                    slot = numbers.pop()
                colours = {
                    label for number, label in hints if label and (not number or number == slot)
                }
                wave_code = colours.pop() if len(colours) == 1 else ""
            wave_indices[pair].append(len(calls))
            sample = tx.onset + round(elapsed[slot] * RATE)
            elapsed[slot] += seconds
            calls.append(
                Call(
                    wav,
                    sample,
                    seconds,
                    slot,
                    *pair,
                    wave_code,
                    indication,
                    headers.get(pair),
                    "elapsed" if sample != tx.onset else "onset",
                )
            )
        for pair, event_slot, label in sorted(encrypted):
            # DSD events have no recording time. A repeated pair
            # cannot tell us which WAV the event belongs to.
            indices = wave_indices[pair]
            if tx.mode == "dmr":
                indices = [
                    i
                    for i in indices
                    if (not event_slot or calls[i].slot == event_slot)
                    and (not label or calls[i].code == label)
                ]
            # An unnumbered indication can cover both slots. Repeated turns
            # on one slot still have no unique match and stay a range event.
            distinct_slots = (
                tx.mode == "dmr"
                and len(indices) == 2
                and {calls[i].slot for i in indices} == {1, 2}
            )
            if (len(indices) == 1 or distinct_slots) and all(v not in ("", "0") for v in pair):
                for i in indices:
                    if calls[i].wav is not None:
                        calls[i].wav.unlink()
                    calls[i] = replace(calls[i], wav=None, encrypted=True)
                continue
            calls.append(
                Call(
                    None,
                    tx.onset,
                    (tx.stop - tx.onset) / RATE,
                    event_slot or (slots[pair][0] if slots[pair] else None),
                    *pair,
                    label or codes.get(pair, ""),
                    True,
                    basis="range",
                )
            )
        if tx.mode == "ysf" and not encrypted and not tx.encrypted:
            matched = speech.fusion(log, [round(c.seconds * 8000) for c in calls])
            if matched:
                calls = [replace(c, frames=data) for c, data in zip(calls, matched, strict=True)]
        calls = [
            replace(c, frames=speech.capture(c.wav, round(c.seconds * 8000)))
            if c.wav and not c.frames and not c.encrypted
            else c
            for c in calls
        ]
        fixes = (
            []
            if tx.encrypted or (tx.mode == "dmr" and encrypted)
            else list(dict.fromkeys(checked(tx.mode, log)))
        )
        return calls, fixes

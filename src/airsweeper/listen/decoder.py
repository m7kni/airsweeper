"""Process boundary for offline readers. No decoder log leaves its private directory."""

from __future__ import annotations

import os
import re
import subprocess
import time
import wave
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Protocol

import numpy as np
from scipy import signal

from airsweeper import decoder_process, decoder_programs, diagnostics, dmr_keyring
from airsweeper.listen import frames as speech
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.positions import Fix, checked
from airsweeper.listen.sync import Transmission
from airsweeper.listen_dmr_data import DMR_WEAK_ALGORITHMS

# The speech worker uses these helpers here; reader tests instrument the execution boundary.
launcher = decoder_process.launcher
stop_group = decoder_process.stop_group
OutputRejected = decoder_process.OutputRejected
_execute = decoder_process.execute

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
    protection: str | None = None  # tier-two protection, never unknown-key encryption
    key_source: str | None = None  # default or published key, when known


class Decoder(Protocol):
    rate: int
    input: Literal["fm", "iq"]

    def command(self, mode: str, path: Path) -> list[str]: ...
    def read(self, folder: Path, tx: Transmission) -> tuple[list[Call], list[Fix]]: ...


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
        result = _execute(
            decoder_programs.command_for(command),
            timeout=timeout,
            cwd=cwd,
            env=env,
            input=input,
            **kwargs,
        )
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
    if tx.mode == "ysf" and isinstance(decoder, Dsd) and (neo := decoder_programs.find("dsd-neo")):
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

    position_fields = ("latitude", "longitude")
    if tx.mode in ("dstar", "m17"):
        # Both sides decode the same checked motion fields. Missing motion
        # is part of the match, not a wildcard for another report at this point.
        position_fields += ("altitude_m", "speed_kmh", "course_deg")
    samples: dict[tuple[float | None, ...], list[int]] = defaultdict(list)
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
            samples[tuple(fields.get(name) for name in position_fields)].append(at)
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
        offsets = samples.get(tuple(getattr(fix, name) for name in position_fields), [])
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
SCRAMBLER_EVENT = re.compile(r"\bScrambler Enc;", re.IGNORECASE)
ALGORITHM = re.compile(r"\bALG: *([0-9A-Fa-f]+)")
BP_LOG = re.compile(r"\b(?:Moto BP|Hytera BP|Basic Privacy)\b", re.IGNORECASE)
BP_SLOT = re.compile(r"\b(?:Slot|SLOT|VCH) ([12])\b")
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
        return decoder_programs.dsd_program(mode)

    def command(self, mode: str, path: Path) -> list[str]:
        command = [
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
        if mode == "dmr" and dmr_keyring.load().entries:
            # Relax DMR RAS/CRC checks for non-default repeaters configured by the keyring.
            command.append("-F")
        return command

    def read(self, folder: Path, tx: Transmission) -> tuple[list[Call], list[Fix]]:
        log = re.sub(r"\x1b\[[0-9;]*m", "", (folder / "diagnostics").read_text(errors="replace"))
        events = (folder / "events").read_text(errors="replace")
        slots: dict[tuple[str, str], deque[int]] = defaultdict(deque)
        headers: dict[tuple[str, str], int] = defaultdict(int)
        encrypted = set()
        weak: dict[tuple[tuple[str, str], int, str], str] = {}
        codes = {}
        dmr_events = defaultdict(set)
        bp_slots = set()
        slot_hint = None
        for line in log.splitlines():
            if bp_slot := BP_SLOT.search(line):
                slot_hint = int(bp_slot[1])
            if slot_hint is not None and BP_LOG.search(line):
                bp_slots.add(slot_hint)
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
                    algorithm = ALGORITHM.search(line)
                    alg = int(algorithm[1], 16) if algorithm else None
                    protection = None
                    if tx.mode == "dmr" and (
                        alg in DMR_WEAK_ALGORITHMS
                        or (alg is None and event_slot and event_slot in bp_slots)
                    ):
                        protection = "obfuscated"
                    elif tx.mode in ("nxdn48", "nxdn96") and alg == 1:
                        protection = "scrambled"
                    if protection:
                        weak[pair, event_slot, label if tx.mode == "dmr" else ""] = protection
                    else:
                        encrypted.add((pair, event_slot, label if tx.mode == "dmr" else ""))
                elif SCRAMBLER_EVENT.search(line):
                    weak[pair, event_slot, label if tx.mode == "dmr" else ""] = "scrambled"
        channel_slots = (
            {number for turns in slots.values() for number in turns} if tx.mode == "dmr" else set()
        )
        pair_slots = {pair: set(turns) for pair, turns in slots.items()}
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
        for (pair, event_slot, label), protection in sorted(weak.items()):
            indices = wave_indices[pair]
            number = event_slot
            if tx.mode == "dmr":
                possible = pair_slots.get(pair, set())
                if not number and len(possible) == 1:
                    number = next(iter(possible))
                if not number and len(channel_slots) > 1:
                    indices = []
                else:
                    indices = [
                        i
                        for i in indices
                        if (not number or calls[i].slot == number)
                        and (not label or calls[i].code == label)
                    ]
            for i in indices:
                calls[i] = replace(calls[i], encrypted=False, protection=protection)
        for pair, event_slot, label in sorted(encrypted):
            # DSD events have no recording time. A repeated pair
            # cannot tell us which WAV the event belongs to.
            indices = wave_indices[pair]
            number = event_slot
            if tx.mode == "dmr":
                possible = pair_slots.get(pair, set())
                if not number and len(possible) == 1:
                    number = next(iter(possible))
                if not number and len(channel_slots) > 1:
                    # An unnumbered event cannot name either slot when its pair is ambiguous.
                    indices = []
                else:
                    indices = [
                        i
                        for i in indices
                        if (not number or calls[i].slot == number)
                        and (not label or calls[i].code == label)
                    ]
            # Repeated turns without a unique slot and WAV stay a range event.
            if len(indices) == 1 and all(v not in ("", "0") for v in pair):
                for i in indices:
                    if calls[i].wav is not None:
                        calls[i].wav.unlink()
                    calls[i] = replace(
                        calls[i],
                        wav=None,
                        encrypted=True,
                        protection=None,
                        key_source=None,
                    )
                continue
            calls.append(
                Call(
                    None,
                    tx.onset,
                    (tx.stop - tx.onset) / RATE,
                    number
                    or (
                        slots[pair][0]
                        if slots[pair] and not (tx.mode == "dmr" and len(channel_slots) > 1)
                        else None
                    ),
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
        if tx.mode == "dmr":
            encrypted_slots = set()
            for pair, slot, _ in encrypted:
                possible = pair_slots.get(pair, set())
                if slot:
                    encrypted_slots.add(slot)
                elif len(possible) == 1:
                    encrypted_slots.add(next(iter(possible)))
            fixes = list(
                dict.fromkeys(
                    fix for fix in checked(tx.mode, log) if fix.slot not in encrypted_slots
                )
            )
        else:
            fixes = [] if tx.encrypted else list(dict.fromkeys(checked(tx.mode, log)))
        return calls, fixes

"""RTL-SDR, through a separate receive-only program.

librtlsdr is under the GPL, so it stays in a process of its own. rtl_sdr does not say how many samples the USB link
lost, so they are counted by the clock. Written from its documentation; not yet tried on a radio.
"""

from __future__ import annotations

import math
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing
from ctypes.util import find_library
from dataclasses import replace
from datetime import UTC, datetime
from os import SEEK_END
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO

import numpy as np

from airsweeper import diagnostics
from airsweeper.sources.base import SETTLE_S, Capture, Pace, RadioInfo, SourceError, Writer
from airsweeper.sources.session import IQChunk, SessionConfig, SourceSession
from airsweeper.sources.stay import Stay

PROGRAM = [sys.executable, str(Path(__file__).with_name("rtl_receiver.py"))]
PATIENCE_S = 15.0
STOP_S = 1.0
STDERR_BYTES = 4096
# Complete lines from rtl-sdr's convenience.c and librtlsdr.c. Status readers get only fixed hints.
_STDERR_HINTS = {
    b"RTL-SDR antenna power failed.": "RTL-SDR cannot set antenna power",
    b"No supported devices found.": "no supported RTL-SDR device was found",
    b"No matching devices found.": "the requested RTL-SDR device was not found",
    b"usb_open error -3": "check USB permissions for the RTL-SDR device",
    b"usb_claim_interface error -6": (
        "the RTL-SDR USB interface is busy; check for another program or a kernel driver"
    ),
}
# the steps of the R820T and R860 tuners, which nearly all sticks use
GAINS = (
    0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0, 29.7,
    32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6,
)  # fmt: skip


def serials() -> list[str]:
    """List without opening a receiver by index."""
    if not find_library("rtlsdr"):
        return []
    try:
        done = subprocess.run(
            [*PROGRAM, "--list"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return []
    diagnostics.log("child", code=done.returncode)
    return re.findall(
        r"^\s*\d+:.*SN:\s*(\S+)\s*$", done.stderr.decode(errors="replace"), re.MULTILINE
    )


def _finish(process: subprocess.Popen[bytes], eof: bool) -> tuple[int, bool]:
    """Reap the child and distinguish a requested stop from an unexpected failure."""
    if eof:
        # Stdout can close just before a failed process becomes waitable.
        try:
            return process.wait(timeout=STOP_S), False
        except subprocess.TimeoutExpired:
            pass
    if (code := process.poll()) is not None:
        return code, False
    process.terminate()
    try:
        code = process.wait(timeout=STOP_S)
    except subprocess.TimeoutExpired:
        process.kill()
        code = process.wait()
        return code, code in (-signal.SIGTERM, -signal.SIGKILL)
    return code, code == -signal.SIGTERM


def _stderr_hint(stderr: BinaryIO) -> str:
    size = stderr.seek(0, SEEK_END)
    # Read one extra byte to recognise a newline just before the window.
    stderr.seek(max(0, size - STDERR_BYTES - 1))
    tail = stderr.read(STDERR_BYTES + 1)
    if size > STDERR_BYTES:
        _, _, tail = tail.partition(b"\n")
    lines = set(tail.split(b"\n")[:-1])  # The last element may be an unfinished line.
    return next((hint for line, hint in _STDERR_HINTS.items() if line in lines), "")


def _controls(messages: list[bytes], mode: int | None, ppm: float | None) -> dict[str, object]:
    chain: dict[str, object] = {}
    if mode is not None:
        expected = f"Enabled direct sampling mode, input {mode}/{'I' if mode == 1 else 'Q'}."
        if mode and expected.encode() not in messages:
            raise SourceError("rtl_sdr did not confirm direct sampling mode")
        chain["direct_sampling"] = mode
    if ppm is not None:
        if ppm and f"Tuner error set to {int(ppm)} ppm.".encode() not in messages:
            raise SourceError("rtl_sdr did not confirm frequency correction")
        chain["ppm"] = ppm
    return chain


def _reset_checked(messages: list[bytes]) -> None:
    if [m for m in messages if m.startswith(b"Bias ")] != [
        b"Bias reset.",
        b"Bias requested.",
        b"Bias reset.",
    ]:
        raise SourceError("RTL-SDR antenna power reset not acknowledged")


class RtlSdr:
    def __init__(
        self,
        serial: str = "",
        *,
        direct_sampling: int | None = None,
        ppm: float | None = None,
        bias_t: bool | None = None,
    ) -> None:
        if bias_t and (bias_t is not True or direct_sampling or not serial.strip()):
            raise SourceError("RTL-SDR antenna power requires tuner mode and an exact serial")
        if not find_library("rtlsdr"):
            raise SourceError("librtlsdr is not installed")
        self._power = bool(bias_t)
        self.serial = serial
        self._mode, self._ppm = direct_sampling, ppm
        self._args = ["--power"] if self._power else []
        if direct_sampling:
            # Osmocom 797f8143 uses a bare -D for Q. Keenerd 0d825fe0
            # requires an argument. A stray numeric argument can become a filename.
            try:
                usage = subprocess.run(
                    [*PROGRAM, "-h"],
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                ).stderr
            except subprocess.TimeoutExpired:
                raise SourceError("rtl_sdr did not report direct sampling options") from None
            if b"-D direct_sampling_mode" in usage:
                self._args.extend(["-D", str(direct_sampling)])
            elif b"-D enable direct sampling" in usage and direct_sampling == 2:
                self._args.append("-D")
            else:
                raise SourceError("rtl_sdr does not advertise the requested direct sampling input")
        if ppm is not None:
            self._args.extend(["-p", str(int(ppm))])

    def describe(self) -> RadioInfo:
        if self._mode:
            return RadioInfo("rtlsdr", 1, 28_800_000, (2_400_000, 2_048_000), 0.83, (0.0,), "cu8")
        return RadioInfo(
            "rtlsdr", 24_000_000, 1_766_000_000, (2_400_000, 2_048_000), 0.83, GAINS, "cu8"
        )

    def start(self, config: SessionConfig) -> SourceSession:
        """Omitting -n keeps rtl_sdr running without a 32-bit sample counter."""
        info = self.describe()
        if (
            not info.low_hz <= config.centre_hz <= info.high_hz
            or not math.isfinite(config.gain)
            or config.rate_hz <= 0
        ):
            raise SourceError("invalid RTL-SDR settings")
        argv = [
            *PROGRAM,
            "-f",
            str(config.centre_hz),
            "-s",
            str(config.rate_hz),
            "-g",
            f"{config.gain:.1f}",
        ]
        argv += [*self._args, *(("-d", self.serial) if self.serial else ()), "-"]
        return _Session(config, argv, self._mode, self._ppm, self._power)

    @property
    def stays(self) -> bool:
        """With antenna power on, only the end of the program proves that the power is off again."""
        return not self._power

    def capture(
        self,
        centre_hz: int,
        rate_hz: int,
        seconds: float,
        gain: float,
        path: Path,
        *,
        stay: Stay | None = None,
    ) -> Capture:
        wanted = round(seconds * rate_hz)
        skip = 2 * round(SETTLE_S * rate_hz)
        # the program works in blocks of 16,384 bytes, so ask for a little more than is kept
        count = wanted + skip // 2 + 65_536
        argv = [*PROGRAM, "-f", str(centre_hz), "-s", str(rate_hz), "-g", f"{gain:.1f}"]
        argv += [*self._args, "-n", str(count), *(("-d", self.serial) if self.serial else ()), "-"]
        left = 2 * wanted
        first = None
        pace = Pace(rate_hz)
        # A pipe for stderr could fill while we're waiting for samples on stdout.
        with (
            TemporaryFile() as stderr,
            subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr, bufsize=0
            ) as process,
        ):
            assert process.stdout is not None
            limit = time.monotonic() + 1.5 * seconds + PATIENCE_S
            pending = b""
            eof = False
            try:
                if stay:
                    stay.pace = pace
                with stay or path.open("wb") as out, closing(Writer(out)) as writer:
                    while left > 0 and (patience := limit - time.monotonic()) > 0:
                        if writer.problem:
                            break
                        if writer.full():
                            time.sleep(0.01)  # the radio then loses samples, which the clock shows
                            continue
                        if stay:
                            if stay.over():
                                break
                            patience = min(patience, 1.0)
                        # The program can stay alive without giving samples.
                        if not select.select([process.stdout], [], [], patience)[0]:
                            if stay:
                                continue
                            break
                        data = process.stdout.read(262_144)
                        if not data:
                            eof = True
                            break
                        if skip:
                            cut = min(skip, len(data))
                            skip -= cut
                            data = data[cut:]
                        # A read can end between I and Q. Carry the byte, but never write or count it alone.
                        data = pending + data
                        paired = len(data) - len(data) % 2
                        pending = data[paired:]
                        data = data[: min(paired, left)]
                        if not data:
                            continue
                        if first is None:
                            first = time.time()
                            if stay:
                                # pread leaves the place where the program writes alone.
                                said = os.pread(stderr.fileno(), 65536, 0).splitlines()
                                chain = _controls(said, self._mode, self._ppm)
                                stay.facts = {"rf_chain": chain or None}
                        writer.put(data)
                        left -= len(data)
                        pace.add(len(data) // 2)
                elapsed = time.time() - first if first else 0.0
            finally:
                code, stopped = _finish(process, eof)
                diagnostics.log("child", code=code)
            if writer.problem:
                raise writer.problem
            failed = code != 0 and (not stopped or self._power)
            if failed or first is None:
                problem = (
                    f"rtl_sdr exited with code {code}"
                    if failed
                    else "rtl_sdr gave no samples; is another program using the radio?"
                )
                hint = _stderr_hint(stderr)
                raise SourceError(f"{problem}: {hint}" if hint else problem)
            stderr.seek(0)
            messages = stderr.read(65536).splitlines()
            chain = _controls(messages, self._mode, self._ppm)
            if self._power:
                _reset_checked(messages)
            if b"Bias reset." in messages:
                chain.update(bias_t_requested=self._power, bias_t_confirmed=False)
        start = datetime.fromtimestamp(first, UTC)
        dropped, gaps = pace.finish()
        return Capture(
            (2 * wanted - left) // 2, dropped, start, elapsed, gaps, rf_chain=chain or None
        )

    def close(self) -> None:
        pass


class _Session(Iterator[IQChunk]):
    """Stream complete pairs. This executable has no command channel for retuning."""

    def __init__(
        self,
        config: SessionConfig,
        argv: list[str],
        mode: int | None,
        ppm: float | None,
        power: bool,
    ) -> None:
        self.config = replace(config, power="requested" if power else "reset")
        self._power = power
        self._mode, self._ppm = mode, ppm
        self._first = 0
        self._skip = 2 * round(SETTLE_S * config.rate_hz)
        self._pending = b""
        self._stopped = False
        with ExitStack() as stack:
            self._stderr = stack.enter_context(TemporaryFile())
            self._process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=self._stderr,
                bufsize=0,
            )
            self._resources = stack.pop_all()

    def __next__(self) -> IQChunk:
        if self._stopped:
            raise StopIteration
        pipe = self._process.stdout
        assert pipe is not None
        deadline = time.monotonic() + 4
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([pipe], [], [], left)[0]:
                break
            data = pipe.read(262_144)
            if not data:
                hint = _stderr_hint(self._stderr)
                self.stop()
                raise SourceError(hint or "rtl_sdr stopped giving samples")
            skip = min(len(data), self._skip)
            self._skip -= skip
            data = self._pending + data[skip:]
            whole = len(data) // 2 * 2
            self._pending = data[whole:]
            if not whole:
                continue
            if not self._first and (self._mode or self._ppm):
                # Read without moving the child's shared file offset.
                messages = os.pread(self._stderr.fileno(), 65536, 0).splitlines()
                _controls(messages, self._mode, self._ppm)
            iq = np.frombuffer(data, np.uint8, count=whole).astype(np.float32)
            iq -= 127.5
            iq /= 127.5
            iq.flags.writeable = False
            chunk = IQChunk(self._first, self.config, iq.view(np.complex64))
            self._first += whole // 2
            return chunk
        self.stop()
        raise SourceError("rtl_sdr timed out")

    def retune(self, centre_hz: int) -> None:
        raise SourceError("rtl_sdr needs a new session to change frequency")

    def set_gain(self, gain: float) -> None:
        raise SourceError("rtl_sdr needs a new session to change gain")

    def stop(self) -> None:
        if not self._stopped:
            self._stopped = True
            with self._resources, self._process:
                code, stopped = _finish(self._process, False)
                diagnostics.log("child", code=code)
                if code != 0 and (not stopped or self._power):
                    hint = _stderr_hint(self._stderr)
                    raise SourceError(hint or f"rtl_sdr exited with code {code}")
                if self._power and self._first:
                    _reset_checked(os.pread(self._stderr.fileno(), 65536, 0).splitlines())

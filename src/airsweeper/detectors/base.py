"""What a detector is, what it is given, and the wrapper for outside programs."""

from __future__ import annotations

import resource
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

import numpy as np
from numpy.typing import NDArray
from scipy import signal

from airsweeper import decoder_programs, diagnostics
from airsweeper.channel import Channel
from airsweeper.diagnostics import run_program
from airsweeper.model import Candidate, Certainty, Evidence, Fact
from airsweeper.sigmf import Reader
from airsweeper.survey import Survey

if TYPE_CHECKING:
    from airsweeper.packet_spec import PacketTrials

OUTPUT_LIMIT = 4_000_000


class ToolError(Exception):
    """An outside program did not finish properly. This never means "nothing heard"."""

    def __init__(self, program: str, reason: str) -> None:
        super().__init__(f"{program}: {reason}")
        self.program = program
        self.reason = reason


@dataclass(frozen=True, slots=True, kw_only=True)
class Inventory(Evidence):
    """A tag reader, with the candidates that are only copies of its modulation."""

    sidebands: Mapping[int, Certainty]


@dataclass(frozen=True, slots=True)
class Context:
    centre_hz: int
    rate_hz: int
    seconds: float
    packet_trials: PacketTrials | None = None  # only during a complete offline sweep
    mains_hz: int | None = None
    subchannel_seconds: float | None = None  # survey duration, absent for a fixed tune

    def run_tool(self, argv: Sequence[str], data: bytes, suffix: str, timeout: float) -> bytes:
        return run_tool(argv, data, suffix, timeout)


def run_tool(argv: Sequence[str], data: bytes, suffix: str, timeout: float) -> bytes:
    """Run a program on data. "{input}" in argv stands for the file that holds it.

    Returns at most 4 MB of what it printed. Nothing it prints is ever logged, because it may hold messages.
    """
    program = argv[0]
    if decoder_programs.find(program) is None:
        diagnostics.log("skip", "MissingTool")
        raise ToolError(program, "missing")
    with tempfile.TemporaryDirectory(prefix="airsweeper-") as folder:
        source = Path(folder) / f"input{suffix}"
        source.write_bytes(data)
        output = Path(folder) / "output"

        def limits() -> None:
            resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_LIMIT, OUTPUT_LIMIT))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        with output.open("wb") as out:
            try:
                done = run_program(
                    # Without the folder: rtl_433 also reads a rate or a format out of its random name.
                    [source.name if part == "{input}" else part for part in argv],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    cwd=folder,
                    env=diagnostics.decoder_env(HOME=folder),
                    check=False,
                    preexec_fn=limits,
                )
            except subprocess.TimeoutExpired as error:
                raise ToolError(program, "timeout") from error
        if done.returncode < 0:
            raise ToolError(program, "crash")
        if done.returncode > 0:
            raise ToolError(program, f"exit {done.returncode}")
        return output.read_bytes()


@lru_cache(maxsize=64)
def _slice_taps(rate: int, width_hz: float) -> NDArray[np.float32]:
    """Share only the filter design, never samples from another span or centre."""
    taps = signal.firwin(255, width_hz / 2, fs=rate).astype(np.float32)
    taps.flags.writeable = False
    return taps


class SliceSubject:
    """The whole slice, for detectors of wide signals and of patterns across many candidates."""

    def __init__(
        self,
        survey: Survey,
        candidates: tuple[Candidate, ...],
        reader: Reader,
        *,
        checkpoint: Callable[[], bool] = lambda: True,
        all_candidates: tuple[Candidate, ...] | None = None,
    ) -> None:
        self.survey = survey
        self.candidates = candidates
        # Every candidate in the slice, for slice detectors that also classify
        # pieces the search did not pass to them through wants().
        self.all_candidates = candidates if all_candidates is None else all_candidates
        self._reader = reader
        self.checkpoint = checkpoint

    def read(self, start_s: float, seconds: float) -> NDArray[np.complex64]:
        rate = self.survey.rate_hz
        return self._reader.read(round(start_s * rate), round(seconds * rate))

    def tune(
        self, centre_hz: float, width_hz: float, start_s: float, seconds: float, rate_hz: float
    ) -> NDArray[np.complex64]:
        """Move centre_hz to 0, keep width_hz and change the rate. Meant for a second or so."""
        iq = self.read(start_s, seconds)
        rate = self.survey.rate_hz
        shift = (centre_hz - self.survey.centre_hz) / rate
        if shift:
            # Reader gives us a fresh array. Keep double precision and span-relative
            # indices across blocks, without a whole span of oscillator scratch.
            # NumPy can reuse the oscillator temporary for large multiplies, which
            # affects rounding. Fold the tail into the last block to avoid a short multiply.
            block = 32_768
            start = 0
            while start < iq.size:
                stop = iq.size if iq.size - start < 2 * block else start + block
                part = iq[start:stop]
                turns = shift * np.arange(start, start + part.size, dtype=np.float64)
                turns -= np.floor(turns)
                part[:] = part * np.exp(-2j * np.pi * turns).astype(np.complex64)
                start = stop
        if width_hz < 0.95 * rate:
            # Crop before resampling: combining the filters changes both ends of short bursts.
            iq = signal.oaconvolve(iq, _slice_taps(rate, width_hz), mode="same")
        if rate_hz != rate:
            divisor = int(np.gcd(round(rate_hz), rate))
            iq = signal.resample_poly(iq, round(rate_hz) // divisor, rate // divisor)
        return iq.astype(np.complex64, copy=False)


class ChannelDetector(Protocol):
    name: str
    version: int
    scope: Literal["channel"]
    types: tuple[str, ...]
    needs: tuple[str, ...]
    facts: Mapping[str, Fact]

    def wants(self, candidate: Candidate) -> bool: ...

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]: ...


class SliceDetector(Protocol):
    name: str
    version: int
    scope: Literal["slice"]
    types: tuple[str, ...]
    needs: tuple[str, ...]
    facts: Mapping[str, Fact]

    def wants(self, candidate: Candidate) -> bool: ...

    def examine(self, subject: SliceSubject, context: Context) -> Iterable[Evidence]: ...


type Detector = ChannelDetector | SliceDetector

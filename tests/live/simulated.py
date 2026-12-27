"""Radios that do not exist, for the real programs in processes of their own.

python -m tests.live.simulated COMMAND ... runs an airsweeper command with these radios behind the "synthetic" driver.
Each radio is opened by one process at a time, like a real one. A file SERIAL.fault in the folder SIMULATED makes it
fail: "unplug" and "hang" give no more samples and never return, "late" does not start to give any.
"""

from __future__ import annotations

import fcntl
import os
import resource
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from airsweeper import cli, sources
from airsweeper.config import Radio, load
from airsweeper.live import app
from airsweeper.live import radio as holder
from airsweeper.sources.base import Capture, RadioInfo, Source, SourceError
from airsweeper.storage import Folder

RATE = 256_000
VOICE_HZ = 100_000_000  # narrow FM with a tone of 1 kHz
AIR_HZ = 100_050_000  # AM with a tone of 1 kHz
BLOCK_S = 0.02


def waves(centre_hz: int, first: int, count: int) -> np.ndarray:
    at = np.arange(first, first + count) / RATE
    fm = 0.3 * np.exp(
        2j * np.pi * (VOICE_HZ - centre_hz) * at + 2.0j * np.sin(2 * np.pi * 1000 * at)
    )
    am = 0.05 * (1 + 0.6 * np.sin(2 * np.pi * 1000 * at))
    am = am * np.exp(2j * np.pi * (AIR_HZ - centre_hz) * at)
    noise = np.random.default_rng(first).normal(0, 1e-3, (count, 2)).view(np.complex128)[:, 0]
    return fm + am + noise


class Simulated:
    def __init__(self, serial: str) -> None:
        self._folder = Path(os.environ["SIMULATED"])
        self._serial = serial
        self._usb = (self._folder / f"{serial}.usb").open("a")
        try:
            fcntl.flock(self._usb, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SourceError("the radio is busy") from error

    def describe(self) -> RadioInfo:
        best = int(os.environ.get("SIMULATED_BEST_RATE", RATE))  # what a plan would record at
        rates = tuple(sorted({best, RATE}, reverse=True))
        return RadioInfo("synthetic", 24_000_000, 1_766_000_000, rates, 0.8, (0.0, 10.0), "ci16_le")

    def _fault(self) -> str:
        try:
            return (self._folder / f"{self._serial}.fault").read_text()
        except OSError:
            return ""

    def capture(
        self, centre_hz: int, rate_hz: int, seconds: float, gain: float, path: Path
    ) -> Capture:
        wanted, done, step = round(seconds * RATE), 0, round(BLOCK_S * RATE)
        start = datetime.now(UTC)
        while self._fault() == "late":
            time.sleep(0.02)
        began = time.monotonic()
        with path.open("wb", buffering=0) as out:
            while done < wanted:
                while self._fault() in ("unplug", "hang"):
                    time.sleep(0.02)
                count = min(step, wanted - done)
                block = np.rint(waves(centre_hz, done, count).view(np.float64) * 20_000)
                out.write(block.astype("<i2").tobytes())
                done += count
                time.sleep(max(0.0, began + done / RATE - time.monotonic()))
        return Capture(done, 0, start, time.monotonic() - began)

    def close(self) -> None:
        self._usb.close()


def driver(radio: Radio) -> Source:
    return Simulated(radio.serial)


def main() -> None:
    vars(sources)["_driver"] = driver
    command, *rest = sys.argv[1:]
    if command == "radio":
        if limit := os.environ.get("SIMULATED_FILE_LIMIT"):
            resource.setrlimit(resource.RLIMIT_FSIZE, (int(limit), int(limit)))
        holder.STALL_S = 1.0
        holder.main()
    elif command == "live":
        folder = Folder(Path(rest[0]))
        app.serve(
            folder, load(folder.config), (sys.executable, "-m", "tests.live.simulated", "radio")
        )
    else:
        sys.exit(cli.main([command, *rest]))


if __name__ == "__main__":
    main()

"""Continuous channel cuts. No budget for strongest bursts and no random reads."""

from __future__ import annotations

import math
import mmap
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from scipy import fft

from airsweeper.channel import Channel, channel_rate, passband
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta, RecordingError, sequential_blocks
from airsweeper.stream_bank import Bank, Cut

type IQ = NDArray[np.complex64]


@dataclass(frozen=True, order=True)
class Tuning:
    """A requested passband in Hz. Multiple detectors can share it."""

    centre: int
    width: int

    def covered(self, meta: Meta) -> bool:
        return 2 * abs(self.centre - meta.centre_hz) + self.width <= (
            meta.usable_hz or meta.rate_hz
        )


PASS_RATE = 16_000_000
HARD_RATE = 64_000_000


def passes(tunings: set[Tuning], rate: int, minimum: dict[Tuning, int]) -> list[dict[Tuning, int]]:
    """Pack unique outputs, leaving the indivisible narrow bank in the last pass."""
    narrow: dict[Tuning, int] = {}
    wide = []
    for tune in sorted(tunings):
        output = channel_rate(max(tune.width, minimum.get(tune, 0) // 2), rate)
        if output > HARD_RATE:
            raise RecordingError(
                f"channel {tune.centre}:{tune.width} needs {output} S/s, limit {HARD_RATE} S/s"
            )
        if output <= 50_000:
            narrow[tune] = output
        else:
            wide.append((tune, output))
    # The sum determines window length. Never split this group to make it fit.
    total = sum(narrow.values())
    if total > HARD_RATE:
        raise RecordingError(f"narrow channels together need {total} S/s, limit {HARD_RATE} S/s")
    target = min(PASS_RATE, HARD_RATE)
    groups = [narrow] if narrow else []
    remaining = [target - total] if narrow else []
    for tune, output in sorted(wide, key=lambda item: -item[1]):
        for index, room in enumerate(remaining):
            if output <= room:
                groups[index][tune] = output
                remaining[index] -= output
                break
        else:
            groups.append({tune: output})
            remaining.append(target - output)
    # Keep the historical order for checkpoint identity and publication.
    return groups[1:] + groups[:1] if total else groups or [{}]


def busy_bank(group: dict[Tuning, int]) -> bool:
    return sum(rate for rate in group.values() if rate <= 50_000) > 1_000_000


def window_seconds(rate: int, busy: bool) -> int:
    """Reader context charged to the pass, excluding the half-second overlap."""
    if rate <= 50_000 and not busy:
        return 60
    # Repeated header measurements need at least four seconds of context.
    return 4 if rate <= 250_000 else 2


class PowerBuffer:
    """One scratch vector per worker. No reader keeps a view after measuring a cut."""

    def __init__(self):
        self.buffer = np.empty(0, np.float32)

    def measure(self, iq: IQ):
        if iq.size > self.buffer.size:
            size = iq.size * np.dtype(np.float32).itemsize
            if size >= 65536 and hasattr(mmap, "MADV_HUGEPAGE"):
                # Advise only our private mapping, never neighbouring heap pages.
                mapping = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
                with suppress(OSError):
                    mapping.madvise(mmap.MADV_HUGEPAGE)
                self.buffer = np.frombuffer(mapping, dtype=np.float32)
            else:
                self.buffer = np.empty(iq.size, np.float32)
        power = self.buffer[: iq.size]
        np.abs(iq, out=power)
        np.square(power, out=power)
        return power


class Filter:
    """One reader window. A shared bank supplies its noise width and filtered IQ."""

    def __init__(
        self,
        meta: Meta,
        tune: Tuning,
        size: int,
        minimum: int = 0,
        *,
        noise_width_hz: float | None = None,
        scratch: PowerBuffer | None = None,
    ) -> None:
        self.scratch = scratch or PowerBuffer()
        self.tune = tune
        self.busy = False
        self.rate = channel_rate(max(tune.width, minimum // 2), meta.rate_hz)
        if noise_width_hz is None:
            # Preserve circular tuning for old cuts extending outside the input band.
            self.bin = round((tune.centre - meta.centre_hz) * size / meta.rate_hz)
            taps = passband(tune.width, self.rate, meta.rate_hz, size)
            n = len(taps)
            self.indices = (np.rint(np.fft.fftfreq(n, 1 / n)).astype(np.int64) + self.bin) % size
            self.scale = float(np.sum(taps**2)) / size
            self.noise_width_hz = self.scale * meta.rate_hz
            self.taps = taps * np.float32(n / size)
        else:
            self.noise_width_hz = noise_width_hz
        self.parts: list[IQ] = []
        self.previous = np.empty(0, np.complex64)
        self.floor: list[float] = []

    @property
    def seconds(self) -> int:
        return window_seconds(self.rate, self.busy)

    def take(self, spectrum: IQ, start: int, duration: float, noise: float) -> None:
        trim = self.rate // 100
        phase = (start * self.bin) % len(spectrum) / len(spectrum)
        iq = fft.ifft(spectrum[self.indices] * self.taps, overwrite_x=True)
        iq *= np.complex64(np.exp(-2j * np.pi * phase))
        self.parts.append(iq[trim : trim + round(self.rate * duration)].copy())
        self.floor.append(noise * self.scale)

    def window(self, start: float) -> Channel | None:
        # Keep half a second of history for frames crossing a decoder window.
        if start % 60 == 0:
            self.previous = np.empty(0, np.complex64)
        iq = np.concatenate([self.previous, *self.parts])
        self.parts.clear()
        begin = start - self.previous.size / self.rate
        if self.rate > 50_000 or self.busy:
            self.previous = iq[-self.rate // 2 :].copy()
        noise = max(float(np.mean(self.floor)), 1e-20)
        self.floor.clear()
        if not iq.size:
            return None
        # A short pulse can disappear in a two-second mean. Use both a mean
        # and a peak over 5 ms steps, including the short final step.
        power = self.scratch.measure(iq)
        step = max(1, self.rate // 200)
        at = np.arange(0, iq.size, step)
        peak = np.max(np.add.reduceat(power, at) / np.minimum(step, iq.size - at))
        snr = 10 * math.log10(max(1e-10, float(peak) / noise))
        mean = 10 * math.log10(max(1e-10, float(power.mean()) / noise))
        centre, width = self.tune.centre, self.tune.width
        times = (Span(begin, begin + iq.size / self.rate),)
        candidate = Candidate(
            0, centre - width // 2, centre + width - width // 2, centre, mean, snr, 1, times
        )
        return Channel(
            candidate, self.rate, iq, times, noise, noise_density=noise / self.noise_width_hz
        )


def _plan(meta: Meta, cuts: list[Cut], size: int, guard: int) -> Bank | None:
    if any(not 0 < c.width <= c.rate or 2 * abs(c.offset) + c.width > meta.rate_hz for c in cuts):
        return None
    # At the admission limits: 6M input points, 7.68M planned output points
    # and at most 6M points in a single row. Leave space for one such inverse.
    return Bank(meta.rate_hz, cuts, bin_grid=(size, guard), budget=416 << 20)


def _batched(
    source: Iterator[IQ], bank: Bank, channels: list[Filter]
) -> Iterator[tuple[int, Tuning, Channel, int]]:
    pending = len(channels)
    for batch in bank.stream(source):
        for row, i in enumerate(batch.rows):
            channels[i].parts.append(batch.iq[row, :])
            channels[i].floor.append(batch.input_power * bank.scales[i])
        pending -= len(batch.rows)
        if pending:
            continue
        # Emit in tuning order, not FFT group order. Decoder windows can
        # overlap but the raw stop always refers to the current hop.
        pending = len(channels)
        stop = batch.stop_input
        if stop % (2 * bank.rate) and not batch.final:
            continue
        for channel in channels:
            span = channel.seconds
            if stop % (span * bank.rate) and not batch.final:
                continue
            start = (stop - 1) // (span * bank.rate) * span
            cut = channel.window(start)
            if cut is not None:
                yield start // 60, channel.tune, cut, stop


def windows(
    path: Path,
    meta: Meta,
    tunings: set[Tuning],
    on_bytes: Callable[[bytes], None] | None = None,
    *,
    on_disk: Callable[[bytes], None] | None = None,
    blocks: Iterator[IQ] | None = None,
    on_iq: Callable[[IQ], None] | None = None,
    minimum: dict[Tuning, int] | None = None,
    scratch: PowerBuffer | None = None,
    job=None,
) -> Iterator[tuple[int, Tuning, Channel, int]]:
    """Yield each window and the raw stop sample. One FFT feeds all channel rates."""
    if meta.rate_hz % 1000 or meta.rate_hz > 50_000_000:
        raise RecordingError("expected a whole number of kS/s up to 50 MS/s")
    rate = meta.rate_hz
    guard, hop = rate // 100, rate // 10
    size = hop + 2 * guard
    minimum = minimum or {}
    scratch = scratch or PowerBuffer()
    groups = passes(tunings, rate, minimum)
    if len(groups) > 1:
        if blocks is not None:
            raise RecordingError("multiple channel passes need a replayable recording")
        for group in groups:
            yield from windows(
                path,
                meta,
                set(group),
                on_bytes,
                on_disk=on_disk,
                on_iq=on_iq,
                minimum=minimum,
                scratch=scratch,
                job=job,
            )
            on_bytes = on_disk = on_iq = None
        return

    def source() -> Iterator[IQ]:
        data = (
            blocks
            if blocks is not None
            else sequential_blocks(path.parent, meta, hop, on_bytes, on_disk, job=job)
        )
        for chunk in data:
            if on_iq is not None and chunk.size:
                # A borrowed view before overlap, mixing or FFT padding.
                view = chunk.view()
                view.flags.writeable = False
                on_iq(view)
            yield chunk

    group = groups[0]
    tunes = sorted(group)
    if not tunes:
        # Still drain the source for the recording digest and full-band observer.
        for _ in source():
            pass
        return
    cuts = [Cut(t.centre - meta.centre_hz, t.width, group[t]) for t in tunes]
    plan = _plan(meta, cuts, size, guard)
    bank = [
        Filter(
            meta,
            t,
            size,
            minimum.get(t, 0),
            noise_width_hz=plan.noise_widths[i] if plan else None,
            scratch=scratch,
        )
        for i, t in enumerate(tunes)
    ]
    if busy_bank(group):
        # Keep a busy bank in memory without reopening the recording by batch.
        for f in bank:
            f.busy = True
    if plan is not None:
        yield from _batched(source(), plan, bank)
        return
    carry = np.zeros(guard, np.complex64)
    first = 0
    # A sentinel flushes the right edge without a duplicate transform.
    for data in _with_tail(source()):
        buf = np.concatenate([carry, data])
        final = not data.size
        while buf.size >= size or (final and buf.size > guard):
            n = min(hop, buf.size - guard)
            block = buf[:size]
            if block.size < size:
                block = np.pad(block, (0, size - block.size))
            spectrum = fft.fft(block)
            # Median exponential power estimates the mean in white noise.
            noise = float(np.median(np.abs(spectrum[::17]) ** 2)) / (size * math.log(2))
            for f in bank:
                f.take(spectrum, first - guard, n / rate, noise)
            buf = buf[n:]
            start = first // (2 * rate) * 2
            first += n
            if first % (2 * rate) == 0 or (final and buf.size <= guard):
                for f in bank:
                    if first % (f.seconds * rate) and not (final and buf.size <= guard):
                        continue
                    channel = f.window(start // f.seconds * f.seconds)
                    if channel is not None:
                        yield start // 60, f.tune, channel, first
        carry = buf.copy()


def _with_tail(source: Iterator[IQ]) -> Iterator[IQ]:
    yield from source
    yield np.empty(0, np.complex64)

"""Shared overlap-save cuts from one continuous stretch of complex samples.

Call Bank.stream separately for each stretch. The caller owns I/O, gaps, decoder
windows and rate selection. Positions and oscillator phase restart at each call.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy import fft

from airsweeper.channel import passband

type IQ = NDArray[np.complex64]


@dataclass(frozen=True)
class Cut:
    """Offset from recording centre, full occupied width and output rate, all in Hz."""

    offset: int
    width: int
    rate: int


type Response = Callable[[Cut, int, int], NDArray[np.float32]]


def _response(cut: Cut, rate: int, size: int) -> NDArray[np.float32]:
    return passband(cut.width, cut.rate, rate, size)


@dataclass(frozen=True)
class Batch:
    """Rows refer to request indices, including duplicates. Input stop is exclusive.

    IQ starts at output sample `first` within this stretch. Noise is input power
    per Hz. Multiply by the corresponding Bank.noise_widths entry for channel power.
    `input_power` is the same estimate before division by the input rate. On
    a bin grid, `final` marks all batches of the final hop, even empty rows.
    """

    rows: tuple[int, ...]
    first: int
    stop_input: int
    iq: IQ
    noise_density: float
    input_power: float
    final: bool


@dataclass
class _Group:
    rows: tuple[int, ...]
    rate: int
    indices: NDArray[np.int64]
    taps: NDArray[np.float32]
    offsets: NDArray[np.int64]
    rotation: IQ | None


class Bank:
    """Plan once for whole kS/s rates. Each input FFT feeds every output rate.

    `response(cut, input_rate, fft_size)` supplies real, unscaled gains in output
    FFT order. The default is the continuous channel filter, not the candidate
    sideband policy. For readers calibrated on integer FFT bins, `bin_grid`
    supplies (size, guard) in input samples and retains bin-centred tuning,
    circular filter shoulders, single-row inverses and the original sample
    rounding. The budget covers plan arrays, input frame and spectrum, plus one
    batch's gather, inverse and output. It excludes setup temporaries,
    FFT library scratch, Python objects and arrays held by the caller.
    """

    def __init__(
        self,
        rate: int,
        cuts: Sequence[Cut],
        *,
        workers: int = 1,
        budget: int = 64 << 20,
        response: Response = _response,
        bin_grid: tuple[int, int] | None = None,
    ) -> None:
        if not 0 < rate <= 50_000_000 or rate % 1000 or not cuts or workers < 1:
            raise ValueError("expected whole kS/s up to 50 MS/s, cuts and positive workers")
        self.rate = rate
        self.workers = workers
        # Keep both ends on the same sample grid at every rate. A fast length
        # that breaks that grid would lose a fraction of a sample on every hop.
        ms = rate // 1000
        fast = fft.next_fast_len(16 * ms)
        self.size = fast if fast % (2 * ms) == 0 else 16 * ms
        self.guard = 2 * ms
        self._bin_grid = bin_grid is not None
        if bin_grid is not None:
            self.size, self.guard = bin_grid
            if not 0 < 2 * self.guard < self.size or self.size % ms or self.guard % ms:
                raise ValueError("expected a whole millisecond grid with two guards")
        self.hop = self.size - 2 * self.guard
        grouped: dict[int, list[int]] = defaultdict(list)
        # Two complex arrays plus room for the subsampled noise estimate.
        available = budget - 17 * self.size
        for i, cut in enumerate(cuts):
            if not 0 < cut.width <= cut.rate <= 50_000_000 or cut.rate % 1000:
                raise ValueError(f"invalid width or output rate for cut {i}")
            if 2 * abs(cut.offset) + cut.width > rate:
                raise ValueError(f"cut {i} outside recording")
            grouped[cut.rate].append(i)
            # Allow for indices, taps and a residual rotation even on exact bins.
            available -= 20 * (self.size * cut.rate // rate) + 8
        self._groups: list[_Group] = []
        self.noise_widths = [0.0] * len(cuts)
        self.scales = [0.0] * len(cuts)
        for output, rows in grouped.items():
            points = self.size * output // rate
            count = available // (24 * points + 64)
            if count < 1:
                raise ValueError(f"{budget} byte bank budget cannot fit a {output} Hz row")
            for start in range(0, len(rows), count):
                batch = tuple(rows[start : start + count])
                self._groups.append(self._plan(cuts, batch, points, response))

    def _plan(
        self, cuts: Sequence[Cut], rows: tuple[int, ...], points: int, response: Response
    ) -> _Group:
        rate = cuts[rows[0]].rate
        offsets = np.array([cuts[i].offset for i in rows], dtype=np.int64)
        centres = np.rint(offsets * self.size / self.rate).astype(np.int64)
        bins = np.rint(np.fft.fftfreq(points, 1 / points)).astype(np.int64)
        indices = centres[:, None] + bins
        taps = np.empty(indices.shape, np.float32)
        for j, i in enumerate(rows):
            gains = response(cuts[i], self.rate, self.size)
            if gains.shape != (points,):
                raise ValueError(f"expected {points} gains for cut {i}")
            taps[j] = gains
            # A shoulder crossing Nyquist must not pick up the opposite band edge.
            if not self._bin_grid:
                taps[j, (indices[j] < -(self.size // 2)) | (indices[j] >= (self.size + 1) // 2)] = 0
            self.scales[i] = float(np.sum(taps[j] ** 2)) / self.size
            self.noise_widths[i] = self.scales[i] * self.rate
        taps *= np.float32(points / self.size)
        indices %= self.size
        residual = offsets * self.size - centres * self.rate
        rotation = None
        if self._bin_grid:
            offsets = centres
        elif residual.any():
            turns = residual / (self.size * rate)
            rotation = np.exp(-2j * np.pi * turns[:, None] * np.arange(points)).astype(np.complex64)
        return _Group(rows, rate, indices, taps, offsets, rotation)

    def stream(self, chunks: Iterable[IQ]) -> Iterator[Batch]:
        """Consume arbitrary contiguous chunks. Empty chunks are not gaps.

        Exhaustion flushes the last partial hop with zero padding. No padding
        samples are returned. Consume every batch before advancing a decoder
        window: one input stop can serve several batches and rates.
        """
        frame = np.zeros(self.size, np.complex64)
        used = self.guard
        first = 0
        for chunk in chunks:
            while chunk.size:
                n = min(self.size - used, chunk.size)
                frame[used : used + n] = chunk[:n]
                used += n
                chunk = chunk[n:]
                if used == self.size:
                    yield from self._transform(frame, first, self.hop)
                    first += self.hop
                    used -= self.hop
                    frame[:used] = frame[self.hop :]
        while used > self.guard:
            frame[used:] = 0
            yield from self._transform(
                frame, first, min(self.hop, used - self.guard), final=used <= self.hop + self.guard
            )
            used -= self.hop
            first += self.hop
            if used > self.guard:
                frame[:used] = frame[self.hop : self.hop + used]

    def _transform(
        self, frame: IQ, first: int, length: int, *, final: bool = False
    ) -> Iterator[Batch]:
        spectrum = fft.fft(frame)
        power = float(np.median(np.abs(spectrum[::17]) ** 2)) / (self.size * math.log(2))
        period = self.size if self._bin_grid else self.rate
        for group in self._groups:
            start = first * group.rate // self.rate
            stop = start + round(length * group.rate / self.rate)
            if self._bin_grid:
                # Even a tail shorter than half an output sample contributes
                # to the noise estimate and must close the reader window.
                stop = start + round(group.rate * (length / self.rate))
            elif stop == start:
                continue
            part = spectrum[group.indices]
            part *= group.taps
            if self._bin_grid:
                # A vectorised multi-row inverse can round differently from a
                # single transform and change even the reported channel SNR.
                for row in range(len(group.rows)):
                    part[row] = fft.ifft(part[row], overwrite_x=True)
            else:
                part = fft.ifft(part, axis=-1, workers=self.workers, overwrite_x=True)
            # At the left guard mix by the exact offset. The residual rotation
            # then removes the fraction of a bin left by the shared FFT.
            phase = ((first - self.guard) % period * group.offsets) % period / period
            part *= np.exp(-2j * np.pi * phase).astype(np.complex64)[:, None]
            if group.rotation is not None:
                part *= group.rotation
            trim = self.guard * group.rate // self.rate
            iq = part[:, trim : trim + stop - start].copy()
            del part
            yield Batch(group.rows, start, first + length, iq, power / self.rate, power, final)
            del iq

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


def _frames(
    chunks: Iterable[IQ], size: int, guard: int, *, batch: int = 1, single_tail: bool = False
) -> Iterator[tuple[int, IQ, int, bool]]:
    """Yield input start, overlapping frames, useful samples and final-hop flag.

    Frames borrow the buffer until the next iteration. A single padded tail
    can include a little of the right guard, as required by listen exports.
    """
    hop = size - 2 * guard
    buf = np.empty(batch * hop + 2 * guard, np.complex64)
    buf[:guard] = 0
    used = guard
    first = 0
    # The first read includes the right guard. Keep the same frame count
    # per FFT: vector and scalar transforms need not round identically.
    limit = buf.size - hop if batch > 1 else buf.size
    for chunk in chunks:
        while chunk.size:
            n = min(limit - used, chunk.size)
            buf[used : used + n] = chunk[:n]
            used += n
            chunk = chunk[n:]
            if used == limit:
                frames = (
                    buf[None, :]
                    if batch == 1
                    else np.lib.stride_tricks.sliding_window_view(buf[:used], size)[::hop]
                )
                length = used - 2 * guard
                yield first, frames, length, False
                first += length
                used = 2 * guard
                buf[:used] = buf[length : length + used]
                limit = buf.size
    if used >= size:
        frames = np.lib.stride_tricks.sliding_window_view(buf[:used], size)[::hop]
        length = len(frames) * hop
        yield first, frames, length, False
        first += length
        used -= length
        buf[:used] = buf[length : length + used]
    while used > guard:
        buf[used:size] = 0
        length = used - guard
        final = single_tail or length <= hop
        yield first, buf[None, :size], length if final else hop, final
        if final:
            break
        used -= hop
        first += hop
        buf[:used] = buf[hop : hop + used]


def _inverse(
    spectrum: IQ,
    indices: NDArray[np.int64],
    taps: NDArray[np.float32],
    workers: int,
    *,
    single_rows: bool = False,
) -> IQ:
    part = spectrum[..., indices]
    part *= taps
    if single_rows:
        # A vectorised multi-row inverse can round differently from a
        # single transform and change even the reported channel SNR.
        for row in range(len(part)):
            part[row] = fft.ifft(part[row], overwrite_x=True)
        return part
    return fft.ifft(part, axis=-1, workers=workers, overwrite_x=True)


def _tiles(
    spectrum: IQ, indices: NDArray[np.int64], taps: NDArray[np.float32], workers: int
) -> Iterator[tuple[int, IQ]]:
    """Bound the gather without changing the rounding of a full inverse.

    PocketFFT visits the gathered array in channel then frame order, sharing
    the rows evenly with the first workers getting the remainder. Only the
    end of each worker's share can take the scalar path. Compute those ends
    separately, then use complete vector groups in every tile. Sixteen is a
    multiple of the complex64 vector widths on both supported architectures.
    """
    frames = len(spectrum)
    channels, points = indices.shape
    step = max(1, (1 << 20) // indices.size)
    if frames <= step:
        yield 0, _inverse(spectrum, indices, taps, workers)
        return

    gains = np.broadcast_to(taps, indices.shape)
    width, extra = divmod(channels * frames, workers)
    ends = []
    stop = 0
    for worker in range(workers):
        rows = width + (worker < extra)
        stop += rows
        if rows % 16:
            channel, frame = np.divmod(np.arange(stop - rows % 16, stop), frames)
            data = spectrum[frame[:, None], indices[channel]] * gains[channel]
            ends.append((frame, channel, fft.ifft(data, overwrite_x=True, workers=1)))

    for start in range(0, frames, step):
        block = spectrum[start : start + step]
        rows = len(block) * channels
        padded = rows + (-rows % (workers * 16))
        data = np.empty((padded, points), np.complex64)
        data[rows:] = 0
        part = data[:rows].reshape(len(block), channels, points)
        np.take(block, indices, axis=1, out=part, mode="clip")
        part *= taps
        part = fft.ifft(data, workers=workers, overwrite_x=True)[:rows].reshape(part.shape)
        for frame, channel, tail in ends:
            inside = (frame >= start) & (frame < start + len(block))
            part[frame[inside] - start, channel[inside]] = tail[inside]
        yield start, part
        del part, data


def batched(
    chunks: Iterable[IQ],
    size: int,
    guard: int,
    centres: NDArray[np.int64],
    bins: NDArray[np.int64],
    taps: NDArray[np.float32],
    workers: int,
) -> Iterator[IQ]:
    """Stream a single integer-bin grid without per-hop noise measurements.

    Supply taps scaled before conversion to float32. Listen hashes the output,
    so this path preserves its phase arithmetic and single padded final frame.
    The gather targets 8 MiB plus vector padding, or one indivisible frame
    across the requested channels if larger. No whole-kS/s restriction.
    """
    points = len(bins)
    trim = guard * points // size
    hop = size - 2 * guard
    batch = max(1, 2_000_000 // hop)
    if workers < 1:
        # Resolve SciPy's relative counts before dividing the inverse work.
        with fft.set_workers(workers):
            workers = fft.get_workers()
    indices = (centres[:, None] + bins) % size
    for first, frames, length, _ in _frames(chunks, size, guard, batch=batch, single_tail=True):
        count = round(length * points / size)
        if not count:
            continue
        spectrum = fft.fft(frames, axis=-1, workers=workers)
        for start, part in _tiles(spectrum, indices, taps, workers):
            starts = first - guard + (start + np.arange(len(part))) * hop
            phase = (starts[:, None] * centres) % size
            part = part[:, :, trim : trim + count // len(frames)]
            part *= np.exp((-2j * np.pi / size) * phase).astype(np.complex64)[:, :, None]
            yield part.transpose(1, 0, 2).reshape(len(centres), -1)
            del part
        del spectrum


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
        forward: Callable[[IQ], IQ] | None = None,
    ) -> None:
        if not 0 < rate <= 50_000_000 or rate % 1000 or not cuts or workers < 1:
            raise ValueError("expected whole kS/s up to 50 MS/s, cuts and positive workers")
        self.rate = rate
        self.workers = workers
        self._forward = forward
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
        for first, frames, length, final in _frames(chunks, self.size, self.guard):
            yield from self._transform(frames[0], first, length, final=final)

    def _transform(
        self, frame: IQ, first: int, length: int, *, final: bool = False
    ) -> Iterator[Batch]:
        spectrum = self._forward(frame) if self._forward else fft.fft(frame)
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
            part = _inverse(
                spectrum, group.indices, group.taps, self.workers, single_rows=self._bin_grid
            )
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

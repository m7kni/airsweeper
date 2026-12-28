"""Step 1: one pass over the samples that gives the noise floor, a waterfall and a map of short bursts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from scipy import fft, ndimage

from airsweeper.sigmf import FULL_SCALE, Reader, RecordingError

VERSION = 1
BIN_HZ = 1220.0
BURST_S = 0.002
ROW_S = 0.1
GROUP = 4  # bins in a cell of the burst map
HANN_ENBW = 1.5  # noise bandwidth of the window, in bins
OVERLAPPED = 1.895  # what a second set of transforms, half a step later, adds: they share 1/36 of their noise
LOWEST_DB = -125.0  # the burst map is made in half-dB steps from here
UNDER = 20  # steps under the floor that the finished map still holds: quiet moments count in a mean
EDGE = 80  # bins on each side of a possible edge of a wide signal, about 100 kHz
EDGE_REACH = 450  # bins from the end of a raised stretch in which its edge may lie
EDGE_DB = 1.0  # the least step that counts as an edge


@dataclass(slots=True)
class Survey:
    centre_hz: int
    rate_hz: int
    seconds: float
    usable_hz: int
    clip: float
    row_s: float
    burst_row_s: float
    averages: float  # independent transforms in one row of the burst map
    freqs: NDArray[np.float64]
    mean_db: NDArray[np.float32]
    floor_db: NDArray[np.float32]
    max_db: NDArray[np.float32]
    waterfall_db: NDArray[np.float16]
    burst_freqs: NDArray[np.float64]
    bursts: NDArray[np.uint8] | None = None  # half-dB steps from UNDER steps below the floor
    dc: complex = 0j  # analysis only, shared with the channel cuts of this pass

    @property
    def bin_hz(self) -> float:
        return self.rate_hz / self.freqs.size

    @property
    def usable(self) -> slice:
        """The bins inside the part of the spectrum that is flat and free of aliases."""
        half = round(self.usable_hz / 2 / self.bin_hz)
        middle = self.freqs.size // 2
        return slice(max(0, middle - half), min(self.freqs.size, middle + half))

    def index(self, hz: float) -> int:
        position = round((hz - self.freqs[0]) / self.bin_hz)
        return min(self.freqs.size - 1, max(0, position))

    def noise_density(self, low_hz: float, high_hz: float) -> float:
        """Noise power per Hz between two frequencies, full scale 1.0."""
        part = self.floor_db[self.index(low_hz) : self.index(high_hz) + 1]
        return float(np.mean(10.0 ** (part / 10.0))) / (HANN_ENBW * self.bin_hz)

    def burst_offset(self) -> NDArray[np.int16]:
        """The floor of each cell of the burst map, in half-dB steps from LOWEST_DB."""
        power = 10 ** (self.floor_db.astype(np.float64) / 10)
        cells = 10 * np.log10(power.reshape(-1, GROUP).mean(axis=1))
        return np.rint((cells - LOWEST_DB) * 2.0).astype(np.int16)

    def noise_rms(self) -> float:
        """The quiet floor of one of I or Q over the whole rate, from the quieter part of the slice."""
        level = float(np.percentile(self.floor_db[self.usable], 20))
        power = 10.0 ** (level / 10.0) / (HANN_ENBW * self.bin_hz) * self.rate_hz
        return float(np.sqrt(power / 2.0))

    def save(self, path: Path) -> None:
        packed = np.clip(np.rint((self.waterfall_db + 150.0) * 1.5), 0, 255).astype(np.uint8)
        temporary = path.with_suffix(".tmp")
        with temporary.open("wb") as out:
            np.savez_compressed(
                out,
                version=VERSION,
                numbers=np.array(
                    [
                        self.centre_hz,
                        self.rate_hz,
                        self.seconds,
                        self.usable_hz,
                        self.clip,
                        self.row_s,
                        self.burst_row_s,
                        self.averages,
                    ]
                ),
                mean_db=self.mean_db,
                floor_db=self.floor_db,
                max_db=self.max_db,
                waterfall=packed,
            )
        temporary.replace(path)

    @classmethod
    def load(cls, path: Path, *, include_waterfall: bool = True) -> Survey:
        """Load a saved survey, leaving the waterfall empty when only summaries are needed."""
        with np.load(path, allow_pickle=False) as data:
            if int(data["version"]) != VERSION:
                raise ValueError("the survey was made by another version")
            n = data["numbers"]
            mean_db = data["mean_db"]
            freqs = _freqs(int(n[0]), int(n[1]), mean_db.size)
            return cls(
                centre_hz=int(n[0]),
                rate_hz=int(n[1]),
                seconds=float(n[2]),
                usable_hz=int(n[3]),
                clip=float(n[4]),
                row_s=float(n[5]),
                burst_row_s=float(n[6]),
                averages=float(n[7]),
                freqs=freqs,
                mean_db=mean_db,
                floor_db=data["floor_db"],
                max_db=data["max_db"],
                waterfall_db=(
                    (data["waterfall"].astype(np.float32) / 1.5 - 150.0).astype(np.float16)
                    if include_waterfall
                    else np.empty((0, 0), np.float16)
                ),
                burst_freqs=freqs.reshape(-1, GROUP).mean(axis=1),
            )


def _freqs(centre_hz: int, rate_hz: int, size: int) -> NDArray[np.float64]:
    return float(centre_hz) + (np.arange(size, dtype=np.float64) - size // 2) * (rate_hz / size)


def transform_size(rate_hz: int) -> int:
    return 2 ** max(8, round(np.log2(rate_hz / BIN_HZ)))


def _steep(part: NDArray[np.float32], raised: NDArray[np.bool_]) -> NDArray[np.bool_]:
    """The raised stretches that begin or end with a step, as a signal does. A sloping floor has none."""
    level = np.pad(ndimage.median_filter(part, 31, mode="nearest").astype(float), EDGE, "edge")
    total = np.concatenate([[0.0], np.cumsum(level)])
    means = (total[EDGE:] - total[:-EDGE]) / EDGE
    step = np.abs(means[EDGE:] - means[:-EDGE])  # between the means on the two sides of a bin
    out = np.zeros_like(raised)
    labels, _ = ndimage.label(raised)
    for (where,) in ndimage.find_objects(labels):
        ends = [
            step[max(0, end - EDGE_REACH) : end + EDGE_REACH] for end in (where.start, where.stop)
        ]
        out[where] = max(float(end.max()) for end in ends) > EDGE_DB
    return out


def _floor(median_db: NDArray[np.float32], usable: slice, spread: float) -> NDArray[np.float32]:
    """The noise level per bin, from the quieter of its neighbours.

    A signal of more than about 300 kHz fills the near neighbourhood, so there a much wider one decides.
    """
    part = median_db[usable]
    near = ndimage.percentile_filter(part, 25, size=min(401, part.size), mode="nearest")
    near = near + 4.34 * 0.674 * spread
    far = ndimage.percentile_filter(part, 10, size=min(4001, 2 * part.size - 1), mode="nearest")
    far = far + 4.34 * 1.282 * spread
    floor = np.where(_steep(part, near > far + 3.0), far, near)
    out = np.empty_like(median_db)
    out[usable] = ndimage.uniform_filter1d(floor, 101, mode="nearest")
    out[: usable.start] = out[usable.start]
    out[usable.stop :] = out[usable.stop - 1]
    return out


def check_float_samples(name: str, iq: NDArray[np.complex64]) -> None:
    """Check normalised float IQ in blocks starting on a 256-sample boundary.

    A burst can saturate the map even when the whole recording is quiet. Allow
    isolated peaks and ample headroom for both components at full scale.
    """
    amplitude = np.abs(iq)
    peak = amplitude.max()
    if peak <= 4:
        return
    if not np.isfinite(peak):
        raise RecordingError(f"{name}: non-finite floating-point samples")
    counts = np.add.reduceat(amplitude > 4, np.arange(0, iq.size, 256))
    if np.any(counts >= 32):
        raise RecordingError(
            f"{name}: floating-point samples repeatedly exceed four times full scale. "
            "Check airsweeper:full_scale and airsweeper:scale before trying again."
        )


# A constant through the periodic Hann window contributes only to bins -1, 0, +1.
_HANN_DC = np.array([-0.5, 1.0, -0.5], np.float32)
_NEAR_DC = np.arange(-4, 5)
_DC_BACKGROUND = np.r_[-64:-8, 9:65]
_MIN_BIAS = 0.25  # cu8 steps on the larger axis
_MAX_BIAS = 2.5
_BIAS_TOLERANCE = 0.1  # steps from the recording mean


def _displaced(bins: NDArray[np.complex64], background: float) -> bool | None:
    """Does this row favour an off-centre signal? Quiet rows have no vote."""
    power = np.mean(np.abs(bins) ** 2, axis=0)
    peak = int(power.argmax())
    if power[peak] <= 4 * background:  # 6 dB above the local floor
        return None

    # Require at least 3 dB more energy on one side of centre. Even unequal
    # sidebands can belong to the centre carrier if their phases track each
    # other. Keep the line for coherence above 0.5, regardless of phase.
    lower, upper = power[:4].sum(), power[5:].sum()
    if max(lower, upper) <= 2 * min(lower, upper):
        return False
    mirror = 8 - peak
    paired = np.mean(bins[:, peak] * bins[:, mirror])
    return bool(abs(paired) <= 0.5 * np.sqrt(power[peak] * power[mirror]))


def _levels(cells: NDArray[np.float32]) -> NDArray[np.uint8]:
    level = (10.0 * np.log10(cells + 1e-20) - LOWEST_DB) * 2.0
    return np.clip(np.rint(level), 0, 255).astype(np.uint8)


class _Cu8Bias:
    """Decide after all rows. Retain only the moments needed to adjust the centre."""

    def __init__(self, rows: int, per_row: int, step: float) -> None:
        self.step = step
        self.means = np.empty(rows, np.complex128)
        self.votes = 0
        self.lines = np.empty((rows, 3), np.complex64)
        self.overlap = np.zeros((rows, per_row, 3), np.complex64)
        self.cells = np.empty((rows, per_row, 2), np.float32)

    def possible(self, row: int, iq: NDArray[np.complex64]) -> bool:
        """Stop collecting as soon as this row rules out a stable in-range bias."""
        mean = iq.mean(dtype=np.complex128)
        self.means[row] = mean
        steps = max(abs(mean.real), abs(mean.imag)) / self.step
        return bool(_MIN_BIAS - _BIAS_TOLERANCE <= steps <= _MAX_BIAS + _BIAS_TOLERANCE)

    def observe(self, row: int, spectra: NDArray[np.complex64], gain: float, later: bool) -> None:
        middle = spectra[:, [-1, 0, 1]] / gain
        if self.overlap.shape[1]:
            self.overlap[row] += 0.5 * middle.reshape(self.overlap.shape[1], -1, 3).mean(axis=1)
        if later:
            return
        self.lines[row] = middle.mean(axis=0)
        nearby = spectra[:, _NEAR_DC] / gain
        nearby[:, 3:6] -= self.means[row] * _HANN_DC
        outside = spectra[:, _DC_BACKGROUND] / gain
        floor = float(np.median(np.mean(np.abs(outside) ** 2, axis=0)))
        vote = _displaced(nearby, floor)
        if vote is not None:
            self.votes += 1 if vote else -1

    def apply(self, waterfall: NDArray[np.float32], bursts: NDArray[np.uint8] | None) -> complex:
        dc = complex(self.means.mean())
        # A transmitter coming or going, or a rotating carrier, is not a fixed
        # receiver bias. Require every row to agree within a tenth of a step.
        if (
            self.votes <= 0
            or not _MIN_BIAS <= max(abs(dc.real), abs(dc.imag)) / self.step <= _MAX_BIAS
            or np.max(np.abs(self.means - dc)) > _BIAS_TOLERANCE * self.step
        ):
            return 0j

        # E|X - b|² = E|X|² + |b|² - 2 Re(E[X] conj(b)). No second IQ pass.
        bias = dc * _HANN_DC

        def delta(lines: NDArray[np.complex64]) -> NDArray[np.float32]:
            return np.abs(bias) ** 2 - 2 * (lines * bias.conj()).real

        centre = waterfall.shape[1] // 2
        part = waterfall[:, centre - 1 : centre + 2]
        part[:] = np.maximum(0, part + delta(self.lines))
        if bursts is not None:
            change = delta(self.overlap)
            self.cells[:, :, 0] += change[:, :, 0] / GROUP
            self.cells[:, :, 1] += change[:, :, 1:].sum(axis=2) / GROUP
            cell = centre // GROUP
            bursts[:, cell - 1 : cell + 1] = _levels(np.maximum(0, self.cells.reshape(-1, 2)))
        return dc


def make_survey(reader: Reader, usable_hz: int = 0, burst_map: bool = True) -> Survey:
    """Survey a recording. Without the burst map, which is never stored, it takes half as long."""
    meta = reader.meta
    rate = meta.rate_hz
    size = transform_size(rate)
    averages = max(1, round(BURST_S * rate / size))
    burst_row_s = averages * size / rate
    per_row = max(1, round(ROW_S / burst_row_s))
    window = np.hanning(size + 1)[:-1].astype(np.float32)
    norm = np.float32(1.0 / window.sum() ** 2)
    block = size * averages * per_row  # one waterfall row
    rows = meta.samples // block
    if rows < 3:
        raise ValueError("the recording is too short to analyse")
    waterfall = np.empty((rows, size), np.float32)
    bursts = np.empty((rows * per_row, size // GROUP), np.uint8) if burst_map else None
    clipped = 0
    bias = None
    if meta.format == "cu8" and not meta.gaps:
        full = meta.full_scale or FULL_SCALE[meta.format]
        bias = _Cu8Bias(rows, per_row if burst_map else 0, 1 / (meta.scale * full))
    limit = 0.985

    def spectrum(
        iq: NDArray[np.complex64], row: int, *, later: bool = False
    ) -> NDArray[np.float32]:
        """The mean power of each bin in each row of the burst map."""
        spectra = fft.fft(iq.reshape(-1, size) * window, axis=1, overwrite_x=True)
        if bias is not None:
            bias.observe(row, spectra, size / 2, later)
        power = (spectra.real**2 + spectra.imag**2) * norm
        return fft.fftshift(power, axes=1).reshape(per_row, averages, size).mean(axis=1)

    for row in range(rows):
        count = block + size // 2
        if meta.format == "cf32_le" and row == rows - 1:
            # Check even the partial last row, without changing the transform input.
            count = meta.samples - row * block
        iq = reader.read(row * block, count)
        if meta.format == "cf32_le":
            check_float_samples(meta.name, iq)
            iq = iq[: block + size // 2]
        parts = iq[:block].view(np.float32)
        clipped += int(np.count_nonzero(np.abs(parts) >= limit))
        if bias is not None and not bias.possible(row, iq[:block]):
            bias = None
        short = spectrum(iq[:block], row)
        waterfall[row] = short.mean(axis=0)
        if bursts is None:
            continue
        # the window hides what falls between two transforms, so a second set looks there
        later = iq[size // 2 :]
        if later.size < block:  # the end of the recording: look at its last part twice
            later = np.concatenate([later, iq[later.size : block]])
        short = 0.5 * (short + spectrum(later, row, later=True))
        cells = short.reshape(per_row, size // GROUP, GROUP).mean(axis=2)
        if bias is not None:
            cell = cells.shape[1] // 2
            bias.cells[row] = cells[:, cell - 1 : cell + 1]
        bursts[row * per_row : (row + 1) * per_row] = _levels(cells)
    dc = bias.apply(waterfall, bursts) if bias is not None else 0j
    waterfall += 1e-20
    freqs = _freqs(meta.centre_hz, rate, size)
    survey = Survey(
        centre_hz=meta.centre_hz,
        rate_hz=rate,
        seconds=rows * block / rate,
        usable_hz=min(usable_hz or meta.usable_hz or round(rate * 0.8), rate),
        clip=clipped / (2 * rows * block),
        dc=dc,
        row_s=block / rate,
        burst_row_s=burst_row_s,
        averages=averages * OVERLAPPED,
        freqs=freqs,
        mean_db=(10 * np.log10(waterfall.mean(axis=0))).astype(np.float32),
        floor_db=np.empty(0, np.float32),
        max_db=(10 * np.log10(waterfall.max(axis=0))).astype(np.float32),
        waterfall_db=(10 * np.log10(waterfall)).astype(np.float16),
        burst_freqs=freqs.reshape(-1, GROUP).mean(axis=1),
    )
    median_db = (10 * np.log10(np.median(waterfall, axis=0))).astype(np.float32)
    # the median of each bin still wobbles by about this much, which pulls a low percentile down
    spread = 1.25 / np.sqrt(rows * per_row * averages)
    survey.floor_db = _floor(median_db, survey.usable, spread)
    if bursts is None:
        return survey
    offset = survey.burst_offset() - UNDER
    for start in range(0, bursts.shape[0], 4096):
        part = bursts[start : start + 4096]
        part[:] = np.clip(part.astype(np.int16) - offset, 0, 255)
    survey.bursts = bursts
    return survey

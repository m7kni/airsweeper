"""Meteor LRPT, Inmarsat-C, Iridium and 406 MHz emergency beacons.

Sources: SatDump's Meteor-M.json (offset QPSK at 72 and 80 ksymbol/s near 137 MHz); the FELCOM 12
manual and inmarsatc (1,200 symbol/s BPSK, 64 rows of 162 symbols in 8.64 s, each row led by one bit
of the unique word sent twice); gr-iridium (25 ksymbol/s, 16 preamble symbols, 12-symbol unique
words); Cospas-Sarsat C/S T.001 (160 ms carrier, biphase-L at 400 bit/s with 1.1 radian, frame
synchronisation, BCH(82,61) and BCH(38,26)); C/S T.018 (spread spectrum and BCH(250,202)).

First generation repairs require all 24 sync bits and a burst starting with a steady carrier.
Only one timing is checked per burst. At most 91964 of 2**21 syndromes admit a first-word
repair. Second generation uses the private reader's metadata-only path. Neither reports IDs.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import cache
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import fft, ndimage, signal, stats

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span, score_count, score_db
from airsweeper.stream_bank import Bank, Cut


def _longest(channel: Channel, seconds: float) -> NDArray[np.complex64]:
    piece = max(channel.pieces, key=lambda s: s.stop - s.start, default=slice(0, 0))
    return channel.iq[piece][: round(seconds * channel.rate_hz)]


def _shift(iq: NDArray, hz: float, rate_hz: float) -> NDArray:
    return iq * np.exp(-2j * np.pi * hz / rate_hz * np.arange(iq.size))


def _pulse(per_symbol: int, alpha: float, span: int) -> NDArray[np.float64]:
    """Root raised cosine with unit energy, span symbols long, made from its spectrum."""
    size = 64 * per_symbol
    f = np.abs(fft.fftfreq(size)) * per_symbol  # in symbol rates
    edge = np.clip((f - (1 - alpha) / 2) / alpha, 0, 1)
    taps = np.roll(fft.ifft(np.sqrt(0.5 + 0.5 * np.cos(np.pi * edge)) * (edge < 1)).real, size // 2)
    half = span * per_symbol // 2
    taps = taps[size // 2 - half : size // 2 + half + 1]
    return taps / np.sqrt(np.sum(taps**2))


class Lrpt:
    """Offset QPSK, squared, has two lines exactly two symbol rates apart. Plain QPSK has none."""

    name = "lrpt"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("lrpt",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"rate": Fact("symbols/s", 70_000, 82_000)}

    BAND_HZ = (136_900_000, 138_100_000)
    RATES = (72_000, 80_000)
    PART_S = (
        0.125  # short, because the signal drifts by up to 30 Hz a second as the satellite passes
    )
    PARTS = 16
    LINE_DB = 9.0

    def wants(self, candidate: Candidate) -> bool:
        inside = self.BAND_HZ[0] <= candidate.centre_hz <= self.BAND_HZ[1]
        return inside and 50_000 <= candidate.width_hz <= 240_000 and candidate.longest_s >= 0.5

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        rate = subject.rate_hz
        size = round(self.PART_S * rate)
        iq = _longest(subject, self.PART_S * self.PARTS)
        count = iq.size // size
        if count < 4 or rate < 200_000:
            return
        parts = iq[: count * size].reshape(count, size)
        # MSK at twice the rate has the same two lines, but a constant level. The fourth moment,
        # with the share of the noise taken out, is 1 for that and 1.13 for this signal
        level = np.abs(parts).astype(np.float64) ** 2
        noise = subject.noise_power
        signal = float(level.mean()) - noise
        fourth = float(np.mean(level**2)) - 4 * signal * noise - 2 * noise**2
        if signal <= 0 or fourth < 1.06 * signal**2:
            return
        power = np.abs(fft.fft(parts**2 * np.hanning(size), axis=1)) ** 2
        step = rate / size
        middle = np.arange(-round(40_000 / step), round(40_000 / step) + 1)  # twice the offset
        best: tuple[float, int, float] | None = None
        for symbols in self.RATES:
            apart = round(symbols / step)
            above, below = power[:, (middle + apart) % size], power[:, (middle - apart) % size]
            floor = np.median(np.concatenate([above, below], axis=1), axis=1)
            pair = np.minimum(above, below) / floor[:, None]
            places = np.argmax(pair, axis=1)
            heights = 10 * np.log10(pair[np.arange(count), places])
            # A LEO pass moves both lines together in a nearly straight line.
            trend = np.polyval(np.polyfit(np.arange(count), places, 1), np.arange(count))
            steady = np.abs(places - trend) * step < 150
            share = float(np.mean(steady & (heights > self.LINE_DB)))
            height = float(np.median(heights))
            if share >= 0.7 and (best is None or height > best[0]):
                best = (height, symbols, share)
        if best:
            yield Evidence(
                "lrpt",
                Certainty.MEASURED,
                score_db(best[0] - self.LINE_DB),
                {"rate": best[1], "carries": "data"},
            )


STD_C_WORD = 0x07EACDDA4E2F28C2


class InmarsatC:
    """BPSK at 1,200 symbols/s with the unique word spread over the frame, two symbols in every 162."""

    name = "inmarsat-c"
    version = 3
    scope: Literal["channel"] = "channel"
    types = ("inmarsat-c",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "rate": Fact("symbols/s", 1_190, 1_210),
        "word_match": Fact("%", 0, 100),
    }

    BAND_HZ = (1_525_000_000, 1_559_000_000)
    SYMBOLS = 1_200
    SPS = 8
    ROW = 162
    ROWS_NEEDED = 23  # 46 symbols, nine tenths right, at 20,736 places: once in 100,000 recordings
    SHARE = 0.9
    SEARCH_ROWS = 64
    SEARCH_SECONDS = 14.0
    SEARCH_FALSE_LIMIT = 2e-6
    RASTER_HZ = 5_000
    RASTER_OFFSET_HZ = 900
    INTERSTITIAL_HZ = RASTER_HZ // 2
    INTERSTITIAL_OFFSET_HZ = INTERSTITIAL_HZ - RASTER_OFFSET_HZ + 20
    OCCUPIED_HALF_HZ = 1_000
    TILE_HZ = 1_600_000
    TILE_RATE = 2_000_000
    TILES_PER_PASS = 2  # up to 448 MB of retained complex64 samples before FFT scratch

    def wants(self, candidate: Candidate) -> bool:
        inside = self.BAND_HZ[0] <= candidate.centre_hz <= self.BAND_HZ[1]
        return inside and candidate.width_hz <= 8_000 and candidate.duty > 0.05

    def examine(self, subject: Channel | SliceSubject, context: Context) -> Iterable[Evidence]:
        if isinstance(subject, SliceSubject):
            yield from self._recover(subject, context.seconds)
            return
        measured = self._symbols(subject)
        if measured is None:
            return
        soft, _ = measured
        rows = soft.size // self.ROW
        grid = np.sign(soft[: rows * self.ROW].reshape(rows, self.ROW))
        grid = grid + np.roll(grid, -1, axis=1)  # each bit of the word is sent twice
        share = self._agreement(grid[:, :-1], 2)
        if rows >= self.ROWS_NEEDED and share >= self.SHARE:
            yield self._evidence(share, round(2 * rows * share), 2 * self.ROWS_NEEDED)

    def _symbols(self, channel: Channel) -> tuple[NDArray[np.float64], float] | None:
        iq = _longest(channel, 18.0)
        seconds = iq.size / channel.rate_hz
        if seconds * self.SYMBOLS < self.ROW * (self.ROWS_NEEDED + 1):
            return None
        spectrum = fft.fft(iq)
        points = round(seconds * self.SYMBOLS * self.SPS)
        half = points // 2
        part = np.zeros(points, np.complex64)
        part[:half] = spectrum[:half]
        part[-half:] = spectrum[-half:]
        base = fft.ifft(part)
        offset = self._carrier(base, seconds, 2_000)
        if offset is None:
            return None
        return self._soft_symbols(base, seconds, offset, self.SPS), offset

    @staticmethod
    def _carrier(base: NDArray[np.complex64], seconds: float, reach_hz: int) -> float | None:
        # Squaring removes BPSK data. This tests line concentration, not received strength.
        squared = fft.fft(base**2, overwrite_x=True)
        reach = round(2 * reach_hz * seconds)
        near = np.abs(np.concatenate([squared[-reach:], squared[: reach + 1]])) ** 2
        top = int(np.argmax(near))
        if near[top] <= 40 * np.median(near):
            return None
        return (top - reach) / (2 * seconds)

    def _soft_symbols(
        self, base: NDArray[np.complex64], seconds: float, offset: float, sps: int
    ) -> NDArray[np.float64]:
        points = base.size
        rate = points / seconds
        shifted = _shift(base, offset, rate)
        filtered = np.convolve(shifted, _pulse(sps, 0.6, 8), mode="same")
        phase = -np.angle(
            np.sum(np.abs(filtered) ** 2 * np.exp(-2j * np.pi * np.arange(points) / sps))
        )
        first = (phase / (2 * np.pi) * sps) % sps
        symbols = filtered[np.rint(np.arange(first, points - 1, rate / self.SYMBOLS)).astype(int)]
        return self._straighten(symbols)

    @staticmethod
    def _agreement(grid: NDArray, weight: int = 1) -> float:
        word = np.array([(STD_C_WORD >> (63 - i)) & 1 for i in range(64)]) * 2 - 1
        rows = np.arange(grid.shape[0])
        shifts = word[(np.arange(64)[:, None] + rows) % 64]
        match = np.abs(shifts @ grid).max() / (weight * rows.size)
        return float(0.5 + 0.5 * match)

    def _evidence(
        self, share: float, count: int, needed: int, target: Candidate | None = None
    ) -> Evidence:
        return Evidence(
            self.name,
            Certainty.MEASURED,
            score_count(count, needed),
            {"rate": self.SYMBOLS, "word_match": round(100 * share, 1), "carries": "data"},
            candidate=target,
        )

    def _spectra(
        self, subject: SliceSubject, tunings: Sequence[int], start: float, seconds: float
    ) -> Iterator[tuple[NDArray[np.complex64], int, int, Sequence[int]]]:
        centre, rate = subject.survey.centre_hz, subject.survey.rate_hz
        if rate <= self.TILE_RATE:
            # One input transform for all the narrow cuts, not one per tuning.
            yield fft.fft(subject.read(start, seconds), overwrite_x=True), centre, rate, tunings
            return
        if rate % 1000 or rate > 50_000_000:
            return  # The wide overlap-save bank uses an integer millisecond grid.

        # Keep the long transforms small on a wide capture. Each pass shares its short
        # input transforms across adjacent tiles, then each tile shares one long FFT.
        count = round(seconds * rate)

        def chunks() -> Iterator[NDArray[np.complex64]]:
            for at in range(0, count, 1 << 20):
                if not subject.checkpoint():
                    return
                yield subject.read(start + at / rate, min(count - at, 1 << 20) / rate)

        per_tile = self.TILE_HZ // self.INTERSTITIAL_HZ
        tiles = [tunings[i : i + per_tile] for i in range(0, len(tunings), per_tile)]
        for first in range(0, len(tiles), self.TILES_PER_PASS):
            group = tiles[first : first + self.TILES_PER_PASS]
            centres = [(steps[0] + steps[-1]) // 2 for steps in group]
            cuts = [
                Cut(
                    hz - centre,
                    min(steps[-1] - steps[0] + 6_000, rate - 2 * abs(hz - centre)),
                    self.TILE_RATE,
                )
                for hz, steps in zip(centres, group, strict=True)
            ]
            bank = Bank(rate, cuts)
            iq = np.empty((len(cuts), round(seconds * self.TILE_RATE)), np.complex64)
            stop = 0
            for batch in bank.stream(chunks()):
                stop = batch.first + batch.iq.shape[1]
                iq[list(batch.rows), batch.first : stop] = batch.iq
            if not subject.checkpoint() or stop != iq.shape[1]:
                return
            for row, hz, steps in zip(iq, centres, group, strict=True):
                yield fft.fft(row, overwrite_x=True), hz, self.TILE_RATE, steps
            del row, iq

    @staticmethod
    def _edges(centre_hz: int, usable_hz: int) -> tuple[float, float]:
        return centre_hz - usable_hz / 2, centre_hz + usable_hz / 2

    def _search_band(self, centre_hz: int, usable_hz: int) -> tuple[int, int] | None:
        """The Inmarsat-C band inside a recording's usable passband, in hertz."""
        edge_low, edge_high = self._edges(centre_hz, usable_hz)
        half = self.OCCUPIED_HALF_HZ
        low = max(self.BAND_HZ[0], math.ceil(edge_low + half))
        high = min(self.BAND_HZ[1], math.floor(edge_high - half))
        return (low, high) if low <= high else None

    def recovers(self, seconds: float, centre_hz: int, usable_hz: int, rate_hz: int) -> bool:
        """Whether slice recovery searches this recording, apart from a deadline or sample gaps."""
        if min(seconds, self.SEARCH_SECONDS) * self.SYMBOLS < self.ROW * (self.SEARCH_ROWS + 1):
            return False
        if self._search_band(centre_hz, usable_hz) is None:
            return False
        return rate_hz <= self.TILE_RATE or (rate_hz <= 50_000_000 and rate_hz % 1000 == 0)

    def _recover(self, subject: SliceSubject, duration: float) -> Iterable[Evidence]:
        seconds = min(duration, self.SEARCH_SECONDS)
        survey = subject.survey
        band = self._search_band(survey.centre_hz, survey.usable_hz)
        if band is None or not self.recovers(
            duration, survey.centre_hz, survey.usable_hz, survey.rate_hz
        ):
            return
        low, high = band
        edge_low, edge_high = self._edges(survey.centre_hz, survey.usable_hz)
        half = self.OCCUPIED_HALF_HZ
        step = self.INTERSTITIAL_HZ
        tunings = list(range(-(-low // step) * step, high + 1, step))
        # A usable-band edge need not line up with the raster. Close any gap left
        # by the first or last grid step without tuning outside the usable band.
        if not tunings or tunings[0] - low > self._reach(tunings[0]):
            tunings.insert(0, low)
        if high - tunings[-1] > self._reach(tunings[-1]):
            tunings.append(high)
        if duration <= seconds:
            starts = (0.0,)
        elif duration < 3 * seconds:
            starts = (0.0, duration - seconds)
        else:
            # Check the end before spending the remaining deadline on the middle.
            starts = (0.0, duration - seconds, (duration - seconds) / 2)
        # Charge every core and interstitial tuning, even if it yields no carrier
        # estimate, and every window, whether overlapping or not. One carrier estimate
        # per cut feeds the word test. The union bound does not require independent cuts.
        trials = (
            2 * self.ROW * 64 * len(tunings) * len(starts)
        )  # polarity, timing, shift, tune, window
        seen = [c.centre_hz for c in subject.candidates]
        for start in starts:
            if not subject.checkpoint():
                return
            for spectrum, centre, rate, steps in self._spectra(subject, tunings, start, seconds):
                for hz in steps:
                    if not subject.checkpoint():
                        return
                    found = self._search_cut(
                        spectrum, centre, rate, hz, (edge_low, edge_high), trials
                    )
                    if found is None:
                        continue
                    carrier, share, matches = found
                    if not low <= carrier <= high or any(abs(x - carrier) <= half for x in seen):
                        continue
                    seen.append(carrier)
                    left, right = carrier - half, carrier + half
                    # Use the reported band, not the wider cut used to find the carrier.
                    # The input FFT is unscaled; Parseval gives mean power by dividing by N².
                    bins_per_hz = spectrum.size / rate
                    bins = np.arange(
                        math.ceil((left - centre) * bins_per_hz),
                        math.ceil((right - centre) * bins_per_hz),
                    )
                    band = spectrum[bins % spectrum.size]
                    power = float(np.vdot(band, band).real) / spectrum.size**2
                    density = survey.noise_density(left, right)
                    noise = max(1e-20, density * (right - left))
                    target = Candidate(
                        -1,
                        left,
                        right,
                        carrier,
                        10 * math.log10(max(1e-3, power / noise - 1)),
                        10 * math.log10(max(1e-20, power)),
                        min(1.0, seconds / survey.seconds),
                        (Span(start, start + seconds),),
                        origin="detector",
                    )
                    yield self._evidence(share, matches, self.SEARCH_ROWS, target)
                del spectrum

    def _reach(self, hz: int) -> int:
        return self.INTERSTITIAL_OFFSET_HZ if hz % self.RASTER_HZ else self.RASTER_OFFSET_HZ

    def _search_cut(
        self,
        spectrum: NDArray[np.complex64],
        centre: int,
        rate: int,
        hz: int,
        edges: tuple[float, float],
        trials: int,
    ) -> tuple[int, float, int] | None:
        # The interstitial steps preserve discovery away from the public 5 kHz grid.
        # A core step keeps its own narrower frequency search clear of those neighbours.
        reach = self._reach(hz)
        sps = 4 if reach == self.RASTER_OFFSET_HZ else 6
        seconds = spectrum.size / rate
        tune = round((hz - centre) * seconds)
        tuned = centre + tune / seconds
        width = reach + self.OCCUPIED_HALF_HZ
        low = math.ceil(max(-width, edges[0] - tuned) * seconds)
        high = math.floor(min(width, edges[1] - tuned) * seconds) + 1
        points = round(seconds * sps * self.SYMBOLS)
        part = np.zeros(points, np.complex64)
        # Each half is contiguous except where it crosses the input FFT's DC bin.
        for start, out in ((tune, part[:high]), (tune + low, part[points + low :])):
            at = start % spectrum.size
            take = min(out.size, spectrum.size - at)
            out[:take] = spectrum[at : at + take]
            out[take:] = spectrum[: out.size - take]
        base = fft.ifft(part, overwrite_x=True)
        offset = self._carrier(base, seconds, reach)
        if offset is None:
            return None
        soft = self._soft_symbols(base, seconds, offset, sps)
        rows = (soft.size - 1) // self.ROW
        if rows < self.SEARCH_ROWS:
            return None
        # Count a pair as one symmetric noise vote, not two. The cut length sets
        # how many votes can disagree without raising the recording's false limit.
        pairs = soft[: rows * self.ROW] + soft[1 : rows * self.ROW + 1]
        share = self._agreement(np.sign(pairs.reshape(rows, self.ROW)))
        matches = int(share * rows + 1e-9)
        if stats.binom.sf(matches - 1, rows, 0.5) * trials > self.SEARCH_FALSE_LIMIT:
            return None
        return round(tuned + offset), share, matches

    @staticmethod
    def _straighten(symbols: NDArray) -> NDArray[np.float64]:
        """Follow the slow turn of the carrier over blocks of 40 symbols."""
        size = symbols.size // 40 * 40
        turn = np.angle(np.sum(symbols[:size].reshape(-1, 40) ** 2, axis=1))
        turn = np.unwrap(turn) / 2
        smooth = np.interp(np.arange(symbols.size), np.arange(turn.size) * 40 + 19.5, turn)
        return (symbols * np.exp(-1j * smooth)).real


AERO_SYNC_32 = (
    np.array([int(bit) for bit in "11100001010110101110100010010011"], dtype=np.int8) * 2 - 1
)
AERO_SYNC_105 = (
    np.array(
        [int(bit) for bit in "1111110000000011001100111100110011111100110000001100001100001111"],
        dtype=np.int8,
    )
    * 2
    - 1
)
AERO_SYNC_84 = (
    np.unpackbits(np.frombuffer(bytes.fromhex("88da1b2f79835ac19ef4d85b11"), "u1")).astype(np.int8)
    * 2
    - 1
)
_AERO_RATES = {
    "inmarsat-aero-600": (600, "data"),
    "inmarsat-aero-1200": (1_200, "data"),
    "inmarsat-aero-10500": (10_500, "data"),
    "inmarsat-aero-8400": (8_400, "mixed"),
}


def _aero_rrc(sps: int, alpha: float) -> NDArray[np.float64]:
    taps = _pulse(sps, alpha, 8)
    return taps / np.sqrt(np.sum(taps**2))


def _aero_carrier_fourth(
    iq: NDArray, rate: float, reach_hz: float = 2_500
) -> tuple[float, float] | None:
    fourth = iq.astype(np.complex128) ** 4
    transformed = fft.fft(fourth)
    spectrum = np.abs(transformed) ** 2
    freqs = fft.fftfreq(fourth.size, 1 / rate)
    near = np.abs(freqs) <= 4 * reach_hz
    if not np.any(near):
        return None
    indices = np.flatnonzero(near)
    peak = indices[int(np.argmax(spectrum[indices]))]
    if spectrum[peak] <= 20 * float(np.median(spectrum[indices])) + 1e-30:
        return None
    offset = float(freqs[peak]) / 4
    if offset:
        n = np.arange(iq.size, dtype=np.float64)
        shifted = iq * np.exp(-2j * np.pi * offset * n / rate)
    else:
        shifted = iq
    dc = np.sum(shifted.astype(np.complex128) ** 4)
    theta = ((float(np.angle(dc)) - np.pi) / 4 + np.pi / 4) % (np.pi / 2) - np.pi / 4
    return offset, theta


def _aero_corr(soft: NDArray[np.float64], pattern: NDArray[np.int8], threshold: float):
    n = pattern.size
    if soft.size < n:
        return []
    dots = np.correlate(soft, pattern.astype(np.float64), "valid")
    energy = np.concatenate([[0.0], np.cumsum(soft**2, dtype=np.float64)])
    denom = np.sqrt(np.maximum(energy[n:] - energy[:-n], 1e-20) * n)
    scores = np.abs(dots) / denom
    peaks, _ = signal.find_peaks(np.r_[0.0, scores, 0.0], height=threshold, distance=max(1, n // 2))
    peaks -= 1
    return [(float(scores[at]), int(at)) for at in peaks]


def _aero_sdpsk(iq: NDArray, rate: float, bit_rate: int) -> list[tuple[float, int]]:
    from math import gcd

    target = bit_rate * 8
    common = gcd(round(rate), target)
    base = (
        iq
        if round(rate) == target
        else signal.resample_poly(iq, target // common, round(rate) // common)
    )
    if base.size < 32:
        return []
    diff = base[1:] * np.conj(base[:-1])
    # The squared differential removes the +-90 degree data and leaves twice
    # the carrier offset. A sample-rate ambiguity is a whole turn per symbol.
    turn = 0.5 * float(np.angle(np.mean(diff**2)))
    if turn:
        diff = diff * np.exp(-1j * turn)
    soft = np.angle(diff).astype(np.float64)
    soft -= np.mean(soft)
    filtered = np.convolve(soft, _aero_rrc(8, 0.4), mode="same")
    found: list[tuple[float, int]] = []
    for phase in range(8):
        symbols = filtered[phase::8]
        for score, at in _aero_corr(symbols, AERO_SYNC_32, 0.82):
            found.append((score, at))
    # Both SDPSK rates use 1200-bit frames (32 sync, 16 header, 1152 coded).
    best = 0.0
    pairs = 0
    for score, at in found:
        if any(0 < abs(other_at - at) <= 1200 + 4 for _, other_at in found if other_at != at):
            pairs += 1
            best = max(best, score)
    if pairs:
        return [(best, pairs)]
    if found:
        # Short recordings may hold only one frame. Demand an exact sync match.
        best = max(score for score, _ in found)
        if best >= 0.97:
            return [(best, 1)]
    return []


def _aero_oqpsk(
    iq: NDArray, rate: float, bit_rate: int, pattern: NDArray[np.int8], threshold: float
) -> list[tuple[float, int]]:
    from math import gcd

    symbol_rate = bit_rate // 2
    target = symbol_rate * 8
    common = gcd(round(rate), target)
    base = (
        iq
        if round(rate) == target
        else signal.resample_poly(iq, target // common, round(rate) // common)
    )
    if base.size < 64:
        return []
    carrier = _aero_carrier_fourth(base, target)
    if carrier is None:
        return []
    offset, theta = carrier
    n = np.arange(base.size, dtype=np.float64)
    shifted = base * np.exp(-2j * np.pi * offset * n / target - 1j * theta)
    taps = _aero_rrc(8, 1.0)
    found: list[tuple[float, int]] = []
    filtered = signal.oaconvolve(shifted, taps.astype(np.complex64), mode="same")
    for phase in range(8):
        i_stream = filtered[phase::8]
        q_stream = filtered[(phase + 4) % 8 :: 8]
        count = min(i_stream.size, q_stream.size)
        if count < 32:
            continue
        i_stream, q_stream = i_stream[:count], q_stream[:count]
        for order in (0, 1):
            for flip in (1.0, -1.0):
                soft = np.empty(2 * count, dtype=np.float64)
                if order == 0:
                    soft[0::2], soft[1::2] = i_stream.real, q_stream.imag * flip
                else:
                    soft[0::2], soft[1::2] = q_stream.imag * flip, i_stream.real
                for score, at in _aero_corr(soft, pattern, threshold):
                    found.append((score, at // 2))
    if not found:
        return []
    best = max(score for score, _ in found)
    return [(best, len(found))]


class Aero:
    """Inmarsat Aero channels at 600, 1200, 10,500 and 8400 bit/s.

    The 600 and 1200 bit/s channels use symmetric differential BPSK with a 32-bit
    frame sync. The 10,500 and 8400 bit/s channels use OQPSK with 64-bit and
    104-bit frame syncs. A sync match is a measured name by rate, not a decoded
    message; the channel reader checks each signal unit CRC-16.
    """

    name = "aero"
    version = 1
    scope: Literal["slice"] = "slice"
    types = tuple(_AERO_RATES)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"rate": Fact("bit/s", 500, 11_000)}
    BAND_HZ = (1_525_000_000, 1_559_000_000)
    SAMPLE_RATE = 50_000
    CHANNEL_WIDTH_HZ = 22_000
    MAX_SECONDS = 6.0
    MAX_PEAKS = 12
    CHUNK_SAMPLES = 131_072
    BANK_CHUNK_SAMPLES = 1 << 20
    BANK_BATCH_CUTS = 16

    def wants(self, candidate: Candidate) -> bool:
        low, high = self.BAND_HZ
        return low <= candidate.centre_hz <= high and candidate.width_hz <= 25_000

    @staticmethod
    def _detect(iq: NDArray, rate: float, bit_rate: int) -> tuple[float, int]:
        if bit_rate in (600, 1200):
            results = _aero_sdpsk(iq, rate, bit_rate)
            return results[0] if results else (0.0, 0)
        if bit_rate == 10_500:
            results = _aero_oqpsk(iq, rate, bit_rate, AERO_SYNC_105, 0.78)
        else:
            results = _aero_oqpsk(iq, rate, bit_rate, AERO_SYNC_84, 0.70)
        return results[0] if results else (0.0, 0)

    @classmethod
    def _tune_chunks(
        cls,
        read: Callable[[int, int], NDArray],
        total: int,
        rate: float,
        centre: float,
        hz: float,
        width: float,
        target: int,
        checkpoint: Callable[[], bool] | None = None,
    ) -> NDArray[np.complex64] | None:
        from math import gcd

        if total <= 0:
            return np.empty(0, np.complex64)
        rate_int = round(rate)
        shift = (hz - centre) / rate
        filter_taps = (
            signal.firwin(255, width / 2, fs=rate).astype(np.float32)
            if width < 0.95 * rate
            else None
        )
        if target != rate_int:
            divisor = gcd(target, rate_int)
            up = target // divisor
            down = rate_int // divisor
        else:
            up = down = 1

        # Align chunk boundaries to exact integer output samples (multiples of down)
        # with an overlap guard wider than the combined FIR and polyphase support so
        # chunked output matches single-shot with exact phase continuity.
        fir_half = 127 if filter_taps is not None else 0
        poly_half = math.ceil(10 * max(up, down) / up) if up != down else 0
        guard_blocks = math.ceil((fir_half + poly_half + 16) / down)
        pad_in = guard_blocks * down
        hop_blocks = max(1, cls.CHUNK_SAMPLES // down)
        hop_in = hop_blocks * down

        out_total = math.ceil(total * up / down)
        out = np.empty(out_total, np.complex64)
        written = 0
        for start in range(0, total, hop_in):
            if checkpoint is not None and not checkpoint():
                return None
            stop = min(total, start + hop_in)
            win_start = max(0, start - pad_in)
            win_stop = min(total, stop + pad_in)
            part = np.asarray(read(win_start, win_stop), dtype=np.complex64)
            actual_in = part.size
            if win_start + actual_in <= start:
                break
            if shift:
                mixed = np.empty_like(part)
                for offset in range(0, actual_in, cls.CHUNK_SAMPLES):
                    end = min(actual_in, offset + cls.CHUNK_SAMPLES)
                    turns = shift * np.arange(win_start + offset, win_start + end, dtype=np.float64)
                    turns -= np.floor(turns)
                    mixed[offset:end] = part[offset:end] * np.exp(-2j * np.pi * turns).astype(
                        np.complex64
                    )
                part = mixed
            if filter_taps is not None:
                part = signal.oaconvolve(part, filter_taps, mode="same").astype(
                    np.complex64, copy=False
                )
            if up != down:
                part = signal.resample_poly(part, up, down).astype(np.complex64, copy=False)
            trim_left = (start - win_start) * up // down
            actual_stop = min(stop, win_start + actual_in)
            if actual_stop == stop and stop < total:
                take = (stop - start) * up // down
            else:
                take = min(part.size - trim_left, math.ceil((actual_stop - start) * up / down))
            take = min(take, out_total - written)
            if take > 0:
                out[written : written + take] = part[trim_left : trim_left + take]
                written += take
            if actual_stop < stop:
                break
        return out[:written]

    @classmethod
    def _tune(
        cls, iq: NDArray, rate: float, centre: float, hz: float, width: float, target: int
    ) -> NDArray[np.complex64]:
        tuned = cls._tune_chunks(lambda a, b: iq[a:b], iq.size, rate, centre, hz, width, target)
        return np.empty(0, np.complex64) if tuned is None else tuned

    def _channelise(
        self,
        subject: SliceSubject,
        start: float,
        window: float,
        pending: Sequence[tuple[float, Candidate | None]],
    ) -> Iterator[tuple[float, Candidate | None, NDArray[np.complex64]]]:
        survey = subject.survey
        rate = survey.rate_hz
        start_sample = round(start * rate)
        count = round(window * rate)
        if count <= 0:
            return
        bank_items: list[tuple[float, Candidate | None]] = []
        fallback_items: list[tuple[float, Candidate | None]] = []
        if self.SAMPLE_RATE < rate <= 50_000_000 and rate % 1000 == 0:
            for item in pending:
                offset = round(item[0] - survey.centre_hz)
                if rate - 2 * abs(offset) >= 2_000:
                    bank_items.append(item)
                else:
                    fallback_items.append(item)
        else:
            fallback_items = list(pending)

        for first in range(0, len(bank_items), self.BANK_BATCH_CUTS):
            if not subject.checkpoint():
                return
            batch_items = bank_items[first : first + self.BANK_BATCH_CUTS]
            cuts = [
                Cut(
                    round(hz - survey.centre_hz),
                    min(self.CHANNEL_WIDTH_HZ, rate - 2 * abs(round(hz - survey.centre_hz))),
                    self.SAMPLE_RATE,
                )
                for hz, _ in batch_items
            ]
            bank = Bank(rate, cuts)
            out_len = math.ceil(count * self.SAMPLE_RATE / rate) + 1
            iq = np.empty((len(cuts), out_len), np.complex64)
            stop = 0

            def chunks() -> Iterator[NDArray[np.complex64]]:
                for at in range(0, count, self.BANK_CHUNK_SAMPLES):
                    if not subject.checkpoint():
                        return
                    take = min(count - at, self.BANK_CHUNK_SAMPLES)
                    piece = subject.read((start_sample + at) / rate, take / rate)
                    if piece.size == 0:
                        return
                    yield piece
                    if piece.size < take:
                        return

            for batch in bank.stream(chunks()):
                end = min(batch.first + batch.iq.shape[1], out_len)
                if end > batch.first:
                    iq[list(batch.rows), batch.first : end] = batch.iq[:, : end - batch.first]
                    stop = max(stop, end)
            if not subject.checkpoint():
                return
            if stop > 0:
                for row, (hz, target) in zip(iq, batch_items, strict=True):
                    yield hz, target, row[:stop]
            del iq

        for hz, target in fallback_items:
            tuned = self._tune_chunks(
                lambda a, b: subject.read((start_sample + a) / rate, (b - a) / rate),
                count,
                rate,
                survey.centre_hz,
                hz,
                self.CHANNEL_WIDTH_HZ,
                self.SAMPLE_RATE,
                checkpoint=subject.checkpoint,
            )
            if tuned is None:
                return
            if tuned.size > 0:
                yield hz, target, tuned

    def _peaks(self, survey) -> list[float]:
        usable = survey.usable
        mean = survey.mean_db[usable].astype(np.float64)
        floor = survey.floor_db[usable].astype(np.float64)
        prominence = mean - floor
        distance = max(1, int(1_000 / survey.bin_hz))
        peaks, _ = signal.find_peaks(prominence, height=2.5, distance=distance)
        if peaks.size == 0:
            return []
        order = np.argsort(prominence[peaks])[::-1][: self.MAX_PEAKS]
        freqs = survey.freqs[usable][peaks[order]]
        return [float(hz) for hz in freqs]

    def examine(self, subject: SliceSubject, context: Context) -> Iterable[Evidence]:
        survey = subject.survey
        low, high = self.BAND_HZ
        edge_low = survey.centre_hz - survey.usable_hz / 2
        edge_high = survey.centre_hz + survey.usable_hz / 2
        if edge_high < low or edge_low > high:
            return
        candidates = list(subject.candidates)
        targets: list[tuple[float, Candidate | None]] = [
            (float(c.centre_hz), c) for c in candidates
        ]
        known = [hz for hz, _ in targets]
        for hz in self._peaks(survey):
            if any(abs(hz - other) <= 6_000 for other in known):
                continue
            targets.append((hz, None))
            known.append(hz)
            if len(targets) >= self.MAX_PEAKS:
                break
        if not targets:
            return
        window = min(float(survey.seconds), self.MAX_SECONDS)
        if window < 1.0:
            return
        if survey.seconds <= window:
            starts = (0.0,)
        elif survey.seconds < 2 * window:
            starts = (0.0, survey.seconds - window)
        else:
            starts = (0.0, survey.seconds - window, (survey.seconds - window) / 2)
        detected: list[tuple[float, float]] = []
        for start in starts:
            if not subject.checkpoint():
                return
            pending = [
                (hz, target)
                for hz, target in targets
                if low <= hz <= high
                and not any(seen_low <= hz <= seen_high for seen_low, seen_high in detected)
            ]
            if not pending:
                break
            for hz, target, tuned in self._channelise(subject, start, window, pending):
                if any(seen_low <= hz <= seen_high for seen_low, seen_high in detected):
                    continue
                if not subject.checkpoint():
                    return
                for type_id, (bit_rate, carries) in _AERO_RATES.items():
                    score, count = self._detect(tuned, self.SAMPLE_RATE, bit_rate)
                    if not score or not count:
                        continue
                    width = 15_000 if bit_rate >= 8_400 else 2_500
                    detected.append((hz - width / 2, hz + width / 2))
                    if target is not None:
                        candidate = target
                    else:
                        power = float(np.mean(np.abs(tuned) ** 2))
                        density = survey.noise_density(round(hz - width / 2), round(hz + width / 2))
                        noise = max(1e-20, density * width)
                        snr = 10 * math.log10(max(1e-3, power / noise - 1))
                        candidate = Candidate(
                            -1,
                            round(hz - width / 2),
                            round(hz + width / 2),
                            round(hz),
                            snr,
                            10 * math.log10(max(1e-20, power)),
                            min(1.0, window / survey.seconds),
                            (Span(start, start + window),),
                            origin="detector",
                        )
                    yield Evidence(
                        type_id,
                        Certainty.MEASURED,
                        score_count(count, 2 if bit_rate in (600, 1200) else 1) * min(1.0, score),
                        {"rate": bit_rate, "carries": carries},
                        candidate=candidate,
                    )
                    break


IRIDIUM_WORDS = {
    "down": (0, 2, 2, 2, 2, 0, 0, 0, 2, 0, 0, 2),
    "up": (2, 2, 0, 0, 0, 2, 0, 0, 2, 0, 2, 2),
}


class Iridium:
    """Bursts that start with 16 fixed symbols and a unique word of 12."""

    name = "iridium"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("iridium",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "bursts": Fact("bursts", 0, 100_000),
        "burst_ms": Fact("ms", 0, 100),
        "direction": Fact(words=frozenset(IRIDIUM_WORDS)),
    }

    BAND_HZ = (1_616_000_000, 1_626_500_000)
    SYMBOLS = 25_000
    SPS = 8
    BURSTS_NEEDED = 2
    BURSTS_TRIED = 16
    MATCH = 0.75
    # A LEO pass moves an L-band carrier by about +/-35 kHz. Search a little wider
    # around the candidate so a burst at either end of the pass still matches.
    DOPPLER_HZ = 40_000

    def wants(self, candidate: Candidate) -> bool:
        inside = self.BAND_HZ[0] - 40_000 <= candidate.centre_hz <= self.BAND_HZ[1] + 40_000
        return inside and 10_000 <= candidate.width_hz <= 200_000

    @staticmethod
    @cache
    def _starts() -> Mapping[str, NDArray[np.float64]]:
        out = {}
        for way, word in IRIDIUM_WORDS.items():
            lead = [0] * 16 if way == "down" else [2, 0] * 8
            levels = np.array([1.0 if turn == 0 else -1.0 for turn in [*lead, *word]])
            train = np.zeros(levels.size * Iridium.SPS)
            train[Iridium.SPS // 2 :: Iridium.SPS] = levels
            shaped = np.convolve(train, _pulse(Iridium.SPS, 0.4, 10), mode="same")
            out[way] = shaped / np.sqrt(np.sum(shaped**2))
        return out

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        rate = subject.rate_hz
        power = ndimage.uniform_filter1d(subject.envelope**2, max(3, round(0.0004 * rate)))
        noise = max(subject.noise_power, 1e-15)
        top = float(np.percentile(power, 99.5))
        if top < 2.5 * noise:
            return
        on = power > max(2.0 * noise, 0.25 * top)
        edges = np.flatnonzero(np.diff(np.concatenate([[0], on.view(np.int8), [0]])))
        starts, stops = edges[::2], edges[1::2]
        lengths = (stops - starts) / rate
        usable = (lengths > 0.0025) & (lengths < 0.03)
        if np.count_nonzero(usable) < self.BURSTS_NEEDED:
            return
        starts, lengths = starts[usable][: self.BURSTS_TRIED], lengths[usable][: self.BURSTS_TRIED]
        found: list[tuple[str, float, float]] = []
        for start, length in zip(starts, lengths, strict=True):
            match, way = self._match(subject.iq[max(0, start - round(0.0008 * rate)) :], rate)
            if match >= self.MATCH:
                found.append((way, match, float(length)))
        if len(found) < self.BURSTS_NEEDED:
            return
        ways = [way for way, _, _ in found]
        yield Evidence(
            "iridium",
            Certainty.MEASURED,
            score_count(len(found), self.BURSTS_NEEDED),
            {
                "bursts": len(found),
                "burst_ms": round(1000 * float(np.median([length for _, _, length in found])), 1),
                "direction": max(set(ways), key=ways.count),
            },
        )

    def _match(self, iq: NDArray[np.complex64], rate: float) -> tuple[float, str]:
        """Best correlation of the start of a burst with the fixed symbols, over time and frequency."""
        seconds = 0.0056  # room for the long preamble of 64 symbols
        part = iq[: round(seconds * rate)]
        if part.size < round(0.002 * rate):
            return 0.0, "down"
        target = self.SYMBOLS * self.SPS
        points = round(part.size * target / rate)
        spectrum = fft.fft(part)
        wide = np.zeros(points, np.complex64)
        half = min(points, part.size) // 2
        wide[:half], wide[-half:] = spectrum[:half], spectrum[-half:]
        fine = fft.ifft(wide)
        length = 28 * self.SPS
        energy = np.convolve(np.abs(fine) ** 2, np.ones(length), mode="valid")
        size = fft.next_fast_len(points + length)
        lines = fft.fft(fine, size)
        step = target / size
        reach = round(self.DOPPLER_HZ / step)
        shifts = np.arange(-reach, reach + 1)
        moved = lines[(np.arange(size) + shifts[:, None]) % size].astype(np.complex64)
        best = (0.0, "down")
        for way, start in self._starts().items():
            template = np.conj(fft.fft(start, size)).astype(np.complex64)
            scores = np.abs(fft.ifft(moved * template, axis=1)[:, : energy.size]) ** 2 / energy
            best = max(best, (float(np.sqrt(scores.max())), way))
        return best


FIXED = tuple(int(b) for b in "111111111111111000101111")
FIXED_TEST = tuple(int(b) for b in "111111111111111011010000")
BCH_FIRST = 0b1001101101100111100011
BCH_SECOND = 0b1010100111001


def _remainder(bits: Iterable[int], polynomial: int) -> int:
    top = 1 << (polynomial.bit_length() - 1)
    value = 0
    for bit in bits:
        value = value << 1 | int(bit)
        if value & top:
            value ^= polynomial
    return value


@cache
def _syndromes(length: int, polynomial: int) -> tuple[list[int], dict[int, tuple[int, ...]]]:
    single = [_remainder([1] + [0] * i, polynomial) for i in reversed(range(length))]
    table: dict[int, tuple[int, ...]] = {s: (i,) for i, s in enumerate(single)}
    for i, s in enumerate(single):
        for j in range(i):
            table[s ^ single[j]] = (i, j)
    return single, table


def _repair(word: NDArray[np.uint8], polynomial: int) -> bool:
    syndrome = _remainder(word, polynomial)
    if not syndrome:
        return True
    single, table = _syndromes(word.size, polynomial)
    errors = table.get(syndrome)
    if errors is None and polynomial == BCH_FIRST:
        for i, s in enumerate(single):
            if pair := table.get(syndrome ^ s):
                errors = (i, *pair)
                break
    if errors is None:
        return False
    word[list(errors)] ^= 1
    return _remainder(word, polynomial) == 0


class Beacon406:
    """A burst of 440 or 520 ms: carrier, then 112 or 144 bits of phase modulation."""

    name = "beacon-406"
    version = 2
    scope: Literal["channel"] = "channel"
    types = ("beacon-406",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "message": Fact(words=frozenset({"short", "long"})),
        "self_test": Fact(flag=True),
        "bursts": Fact("bursts", 0, 100),
    }

    BAND_HZ = (405_990_000, 406_110_000)
    CARRIER_S = 0.16
    BITS = 400.0

    def wants(self, candidate: Candidate) -> bool:
        inside = self.BAND_HZ[0] <= candidate.centre_hz <= self.BAND_HZ[1]
        return inside and candidate.width_hz <= 30_000 and candidate.on_air_s >= 0.1

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        rate = subject.rate_hz
        best: tuple[Certainty, bool, bool] | None = None
        count = 0
        for piece in subject.pieces:
            iq = subject.iq[piece]
            if iq.size < 0.4 * rate:
                continue
            power = ndimage.uniform_filter1d(np.abs(iq) ** 2, round(0.004 * rate))
            noise = max(subject.noise_power, 1e-15)
            level = noise + 0.3 * (float(power.max()) - noise)
            if level < 1.3 * noise:
                continue
            on = ndimage.binary_closing(power > level, np.ones(round(0.01 * rate)))
            edges = np.flatnonzero(np.diff(np.concatenate([[0], on.view(np.int8), [0]])))
            for start, stop in edges.reshape(-1, 2):
                if not 0.4 < (stop - start) / rate < 0.58:
                    continue
                # a few samples more, so that the last bit is whole
                result = self.burst(iq[start : stop + round(0.006 * rate)], rate)
                if result is None:
                    continue
                found = result[:3]
                count += 1
                if best is None or found[0] > best[0]:
                    best = found
        if best is None:
            return
        certainty, long, test = best
        yield Evidence(
            "beacon-406",
            certainty,
            score_count(count, 1),
            {
                "message": "long" if long else "short",
                "self_test": test,
                "bursts": count,
                "carries": "data",
            },
        )

    def burst(
        self, iq: NDArray[np.complex64], rate: float
    ) -> tuple[Certainty, bool, bool, NDArray[np.uint8], float] | None:
        """Return certainty, length flag, test flag, private bits and carrier offset."""
        lead = iq[round(0.01 * rate) : round((self.CARRIER_S - 0.01) * rate)]
        size = 8 * lead.size
        line = np.abs(fft.fft(lead * np.hanning(lead.size), size)) ** 2
        top = int(np.argmax(line))
        hz = fft.fftfreq(size, 1 / rate)[top]
        steady = _shift(lead, hz, rate)
        if np.abs(steady.mean()) ** 2 < 0.25 * np.mean(np.abs(steady) ** 2):
            return None
        # a biphase bit has no mean, so 45% of the carrier stays, and shows how its phase wanders
        turned = _shift(iq, hz, rate)
        size = round(0.02 * rate)
        turned = turned * np.exp(-1j * np.angle(ndimage.uniform_filter1d(turned, size)))
        total = np.concatenate([[0.0], np.cumsum(turned.imag)])
        size_total = np.concatenate([[0.0], np.cumsum(np.abs(turned))])
        best: tuple[float, NDArray[np.float64]] | None = None
        fixed = np.array([FIXED, FIXED_TEST]).T * 2.0 - 1.0
        for bit in rate / np.arange(396.0, 404.5, 1.0):  # the standard allows 1%
            starts = np.arange(0.15 * rate, 0.18 * rate, bit / 16)
            at = np.rint(starts[:, None] + np.arange(25) * bit).astype(int)
            middle = np.rint(starts[:, None] + (np.arange(24) + 0.5) * bit).astype(int)
            soft = 2 * total[middle] - total[at[:, :-1]] - total[at[:, 1:]]
            match = soft @ fixed / (size_total[at[:, -1:]] - size_total[at[:, :1]] + 1e-20)
            k, which = np.unravel_index(int(np.argmax(np.abs(match))), match.shape)
            places = starts[k] + np.arange(0, 144.5, 0.5) * bit
            places = np.rint(places[places < turned.size]).astype(int)
            whole = total[places]
            pairs = (whole.size - 1) // 2
            values = (
                2 * whole[1 : 2 * pairs : 2]
                - whole[0 : 2 * pairs - 1 : 2]
                - whole[2 : 2 * pairs + 1 : 2]
            )
            quality = float(np.abs(values).sum())
            if abs(match[k, which]) > 0.4 and (best is None or quality > best[0]):
                best = (quality, values * np.sign(match[k, which]))
        if best is None or best[1].size < 112:
            return None
        bits = (best[1] > 0).astype(np.uint8)
        wrong = [int(np.count_nonzero(bits[:24] != np.array(f))) for f in (FIXED, FIXED_TEST)]
        if min(wrong) > 2:
            return None

        def checked(word: NDArray[np.uint8], polynomial: int) -> bool:
            if min(wrong):
                return _remainder(word, polynomial) == 0
            return _repair(word, polynomial)

        good = checked(bits[24:106], BCH_FIRST)
        long = bool(bits[24])
        if long:
            good = good and bits.size >= 144 and checked(bits[106:144], BCH_SECOND)
        return (
            Certainty.DECODED if good else Certainty.MEASURED,
            long,
            wrong[1] < wrong[0],
            bits[: 144 if long else 112],
            float(hz),
        )


class SecondGeneration:
    """One complete second of spread-spectrum chips, including the preamble."""

    name = "beacon-406-sgb"
    version = 1
    scope: Literal["channel"] = "channel"
    types = (name,)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"self_test": Fact(flag=True)}

    def wants(self, candidate: Candidate) -> bool:
        low, high = Beacon406.BAND_HZ
        return (
            low <= candidate.centre_hz <= high
            and 24000 <= candidate.width_hz <= 150000
            and candidate.longest_s >= 0.8
        )

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        from airsweeper import listen_sgb

        rate = round(subject.rate_hz)
        if rate < 76800:
            return
        for piece in subject.pieces:
            samples = subject.iq[piece]
            for start in range(0, samples.size, rate):
                for _, _, fields in listen_sgb.read(
                    samples[start : start + 2 * rate], rate, self.name, metadata_only=True
                ):
                    yield Evidence(
                        self.name,
                        Certainty.DECODED,
                        score_count(1, 1),
                        {"self_test": fields["self_test"]},
                    )
                    return


DETECTORS = (Lrpt(), InmarsatC(), Aero(), Iridium(), Beacon406(), SecondGeneration())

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

from collections.abc import Iterable, Mapping
from dataclasses import replace
from functools import cache
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import fft, ndimage, signal, stats

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span, score_count, score_db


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
            steady = np.abs(places - np.median(places)) * step < 150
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
    version = 2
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
    SEARCH_CUTS = 16
    SEARCH_FALSE_LIMIT = 2e-6
    SEARCH_SPECTRA = 96
    SEARCH_RISE = 10**0.1  # 1 dB over the local floor, only to propose a cut
    SEARCH_HALF_HZ = 1_450  # keep a full 1.92 kHz carrier with room for the tuning estimate
    SEARCH_OFFSET_HZ = 500

    def wants(self, candidate: Candidate) -> bool:
        inside = self.BAND_HZ[0] <= candidate.centre_hz <= self.BAND_HZ[1]
        return inside and candidate.width_hz <= 8_000 and candidate.duty > 0.05

    def examine(self, subject: Channel | SliceSubject, context: Context) -> Iterable[Evidence]:
        if isinstance(subject, SliceSubject):
            yield from self._recover(subject)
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

    def _symbols(
        self, channel: Channel, *, search: bool = False
    ) -> tuple[NDArray[np.float64], float] | None:
        iq = _longest(channel, 18.0)
        seconds = iq.size / channel.rate_hz
        needed = self.SEARCH_ROWS if search else self.ROWS_NEEDED
        if seconds * self.SYMBOLS < self.ROW * (needed + 1):
            return None
        spectrum = fft.fft(iq)
        rate = self.SYMBOLS * self.SPS
        points = round(seconds * rate)
        rate = points / seconds
        half = points // 2
        if search:
            half = round(self.SEARCH_HALF_HZ * seconds)
        part = np.zeros(points, np.complex64)
        part[:half] = spectrum[:half]
        part[-half:] = spectrum[-half:]
        base = fft.ifft(part)
        # squaring removes the data; the line it leaves is at twice the offset
        squared = np.abs(fft.fft(base**2)) ** 2
        reach = round((2 * self.SEARCH_OFFSET_HZ if search else 4_000) * seconds)
        near = np.concatenate([squared[-reach:], squared[: reach + 1]])
        top = int(np.argmax(near))
        if near[top] < 40 * np.median(near):
            return None
        offset = (top - reach) / seconds / 2
        base = _shift(base, offset, rate)
        base = np.convolve(base, _pulse(self.SPS, 0.6, 8), mode="same")
        phase = -np.angle(
            np.sum(np.abs(base) ** 2 * np.exp(-2j * np.pi * np.arange(points) / self.SPS))
        )
        first = (phase / (2 * np.pi) * self.SPS) % self.SPS
        symbols = base[np.rint(np.arange(first, points - 1, rate / self.SYMBOLS)).astype(int)]
        return self._straighten(symbols), offset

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

    def _proposals(self, subject: SliceSubject, seconds: float) -> list[Candidate]:
        survey = subject.survey
        low = max(self.BAND_HZ[0], survey.centre_hz - survey.usable_hz / 2 + 3_000)
        high = min(self.BAND_HZ[1], survey.centre_hz + survey.usable_hz / 2 - 3_000)
        if high <= low:
            return []
        # The normal survey's bins are about as wide as this signal. Average a limited
        # number of finer spectra to see small humps, even on top of a raised band.
        size = 2 ** min(19, max(8, round(np.log2(survey.rate_hz / 200))))
        step = survey.rate_hz / size
        window = np.hanning(size + 1)[:-1].astype(np.float32)
        first = max(-size // 2, int(np.floor((low - survey.centre_hz - 5_000) / step)))
        stop = min(size // 2, int(np.ceil((high - survey.centre_hz + 5_000) / step)))
        bins = np.arange(first, stop)
        power = np.zeros(bins.size, np.float64)
        last = round(seconds * survey.rate_hz) - size
        for start in np.linspace(0, last, self.SEARCH_SPECTRA).astype(int):
            part = subject.read(start / survey.rate_hz, size / survey.rate_hz)
            spectrum = fft.fft(part * window)[bins]
            power += spectrum.real**2 + spectrum.imag**2
        power /= self.SEARCH_SPECTRA * float(window.sum()) ** 2
        hz = survey.centre_hz + bins * step
        middle = (hz >= low) & (hz <= high)
        # A narrow local rise is a proposal, not evidence. Comparing with the nearby
        # median, not the slice floor, avoids filling the shortlist with a raised band.
        smooth = ndimage.uniform_filter1d(power, max(1, round(1_200 / step)))
        floor = ndimage.median_filter(power, max(3, round(9_000 / step) | 1))
        contrast = smooth / np.maximum(floor, 1e-30)
        for known in subject.candidates:
            a, b = np.searchsorted(hz, [known.centre_hz - 1_500, known.centre_hz + 1_500])
            contrast[a:b] = 0
        peaks, _ = signal.find_peaks(
            np.where(middle, contrast, 0),
            height=self.SEARCH_RISE,
            distance=max(1, round(1_600 / step)),
        )
        top = sorted(peaks, key=lambda i: -contrast[i])[: self.SEARCH_CUTS]
        return [
            Candidate(
                -1,
                round(hz[i]) - 1_000,
                round(hz[i]) + 1_000,
                round(hz[i]),
                10 * float(np.log10(contrast[i] - 1)),
                10 * float(np.log10(smooth[i])),
                seconds / survey.seconds,
                (Span(0.0, seconds),),
                origin="detector",
            )
            for i in top
        ]

    def _recover(self, subject: SliceSubject) -> Iterable[Evidence]:
        seconds = min(subject.survey.seconds, self.SEARCH_SECONDS)
        if seconds * self.SYMBOLS < self.ROW * (self.SEARCH_ROWS + 1):
            return
        proposals = self._proposals(subject, seconds)
        if not proposals:
            return
        for channel in subject.channels(proposals, seconds):
            measured = self._symbols(channel, search=True)
            if measured is None:
                continue
            soft, offset = measured
            rows = (soft.size - 1) // self.ROW
            if rows < self.SEARCH_ROWS:
                continue
            # Combine the two copies before making one vote per row. Longer cuts can
            # tolerate more errors without increasing the chance of a random match.
            pairs = soft[: rows * self.ROW] + soft[1 : rows * self.ROW + 1]
            share = self._agreement(np.sign(pairs.reshape(rows, self.ROW)))
            matches = int(share * rows + 1e-9)
            trials = 2 * self.ROW * 64 * self.SEARCH_CUTS  # polarity, timing, word shift, cut
            if stats.binom.sf(matches - 1, rows, 0.5) * trials > self.SEARCH_FALSE_LIMIT:
                continue
            centre = round(channel.centre_hz + offset)
            if not self.BAND_HZ[0] <= centre <= self.BAND_HZ[1]:
                continue
            target = replace(
                channel.candidate, centre_hz=centre, low_hz=centre - 1_000, high_hz=centre + 1_000
            )
            yield self._evidence(share, matches, self.SEARCH_ROWS, target)

    @staticmethod
    def _straighten(symbols: NDArray) -> NDArray[np.float64]:
        """Follow the slow turn of the carrier over blocks of 40 symbols."""
        size = symbols.size // 40 * 40
        turn = np.angle(np.sum(symbols[:size].reshape(-1, 40) ** 2, axis=1))
        turn = np.unwrap(turn) / 2
        smooth = np.interp(np.arange(symbols.size), np.arange(turn.size) * 40 + 19.5, turn)
        return (symbols * np.exp(-1j * smooth)).real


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

    def wants(self, candidate: Candidate) -> bool:
        inside = self.BAND_HZ[0] - 40_000 <= candidate.centre_hz <= self.BAND_HZ[1] + 40_000
        return inside and 10_000 <= candidate.width_hz <= 120_000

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
        shifts = np.arange(-round(8_000 / step), round(8_000 / step) + 1)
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


DETECTORS = (Lrpt(), InmarsatC(), Iridium(), Beacon406(), SecondGeneration())

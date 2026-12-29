"""POCSAG, FLEX and ERMES paging.

POCSAG: ITU-R M.584-2 annex 1. FLEX: M.584-2 annex 2 for the frame and its checks, with the sync codes and the order of
the bits as GNU Radio and multimon-ng read them. ERMES: ETS 300 133-4, clauses 5.4, 6.2 and 9.3.

All three shift the frequency of a steady carrier. Each detector averages the frequency over a symbol, at five places
in each symbol, and looks for the sync word with any offset, any deviation and either polarity.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, FactValue, score_count

STEPS = 5  # places tried in each symbol
DEVIATION_HZ = (1200.0, 7000.0)
MAX_HITS = 200

type Bits = NDArray[np.uint8]


@dataclass(frozen=True, slots=True)
class _Hit:
    """A sync word: the middle of its first symbol, in samples, and how to read what follows."""

    at: float
    match: float  # below zero when a 1 is the lower frequency
    middle_hz: float
    deviation_hz: float


class _Frequency:
    """The frequency of a channel over time, which can be averaged over any stretch."""

    def __init__(self, channel: Channel) -> None:
        self.rate_hz = channel.rate_hz
        step = channel.phase_step_hz
        # Noise would pull the carrier of a short burst towards zero.
        on = channel.active[1:] & channel.active[:-1]
        middle = float(np.median(step[on])) if on.any() else 0.0
        # A brief rise in power can put the rest of a continuous transmission
        # below the activity threshold. Limit wild FM steps without muting symbols.
        kept = np.clip(step - middle, -9000, 9000)
        self.sum = np.concatenate([[0.0], np.cumsum(kept, dtype=np.float64)])

    def _until(self, at: NDArray[np.float64]) -> NDArray[np.float64]:
        at = np.clip(at, 0, self.sum.size - 1.001)
        whole = at.astype(np.int64)
        return self.sum[whole] + (at - whole) * (self.sum[whole + 1] - self.sum[whole])

    def read(self, middle: NDArray[np.float64], baud: float) -> NDArray[np.float64]:
        """Mean frequency over the middle 80% of symbols."""
        half = 0.4 * self.rate_hz / baud
        return (self._until(middle + half) - self._until(middle - half)) / (2 * half)

    def after(self, hit: _Hit, first: float, count: int, baud: float) -> NDArray[np.float64]:
        """Symbols from sample first on, scaled so that the sync word is +1 and -1."""
        values = self.read(first + np.arange(count) * self.rate_hz / baud, baud)
        return (values - hit.middle_hz) / (hit.deviation_hz * np.sign(hit.match))

    def holds(self, first: float, count: int, baud: float) -> bool:
        return first >= 0 and first + count * self.rate_hz / baud < self.sum.size

    def search(
        self, word: str, baud: float, least: float, *, polarity: Literal[-1, 1] | None = None
    ) -> list[_Hit]:
        """Every qualifying sync, optionally limited to one correlation sign."""
        samples = self.rate_hz / baud
        count = int((self.sum.size - 1) / samples) - 1
        size = len(word)
        if count < size + 2:
            return []
        places = (np.arange(count * STEPS) / STEPS + 0.5) * samples
        x = self.read(places, baud).reshape(count, STEPS)
        signs = np.array([1.0 if c == "1" else -1.0 for c in word])
        lean = signs.mean()
        spread = size * (1 - lean**2)
        starts = count - size + 1
        product = np.zeros((starts, STEPS))
        for k, sign in enumerate(signs - lean):
            product += sign * x[k : k + starts]
        pad = np.zeros((1, STEPS))
        sums = np.concatenate([pad, np.cumsum(x, axis=0)])
        squares = np.concatenate([pad, np.cumsum(x * x, axis=0)])
        mean = (sums[size:] - sums[:-size]) / size
        power = np.maximum(squares[size:] - squares[:-size] - size * mean**2, 1.0)
        match = (product / np.sqrt(power * spread)).reshape(-1)
        strength = np.abs(match) if polarity is None else match * polarity
        peaks, _ = signal.find_peaks(strength, height=least, distance=STEPS * size // 2)
        gain = np.abs(product).reshape(-1) / spread
        hits = []
        for peak in peaks[:MAX_HITS].tolist():
            if DEVIATION_HZ[0] <= gain[peak] <= DEVIATION_HZ[1]:
                sign = float(np.sign(match[peak]))
                middle = float(mean.reshape(-1)[peak] - sign * gain[peak] * lean)
                hits.append(_Hit(float(places[peak]), match[peak], middle, float(gain[peak])))
        return hits


def _repairs() -> tuple[NDArray[np.int64], NDArray[np.int64]]:
    """The remainder that each bit of a BCH(31,21) word adds, and the bit to blame for a remainder."""
    remainder = np.zeros(31, np.int64)
    value = 1
    for k in range(30, -1, -1):
        remainder[k] = value
        value <<= 1
        if value & 0x400:
            value ^= 0x769  # x^10 + x^9 + x^8 + x^6 + x^5 + x^3 + 1
    blame = np.full(1024, -1)
    blame[remainder] = np.arange(31)
    return remainder, blame


REMAINDER, BLAME = _repairs()


def _repair(words: Bits) -> tuple[Bits, NDArray[np.bool_]]:
    """Check rows of 32 bits, mending one wrong bit in each. A random row passes 1 time in 62."""
    words = words.copy()
    left = np.bitwise_xor.reduce(np.where(words[:, :31] == 1, REMAINDER, 0), axis=1)
    odd = words.sum(axis=1) % 2 == 1
    wrong = np.where(left == 0, 31, BLAME[left])
    good = np.where(left == 0, True, odd & (wrong >= 0))
    mend = np.flatnonzero(odd & good)
    words[mend, wrong[mend]] ^= 1
    # a bare carrier or plain reversals can pass, and prove nothing
    ones = words.sum(axis=1)
    dull = (ones == 0) | (ones == 32) | (np.diff(words.astype(np.int8), axis=1) != 0).all(axis=1)
    return words, good & ~dull


def _summed(words: Bits, good: NDArray[np.bool_]) -> int | None:
    """The first word, if it passes its code and its four-bit fields add up (M.584-2 annex 2)."""
    value = int(words[0, :21] @ (1 << np.arange(21)))
    total = sum((value >> k) & 15 for k in range(0, 21, 4))
    return value if good[0] and total & 15 == 15 else None


def _has_run(good: NDArray[np.bool_], count: int) -> NDArray[np.bool_]:
    """Which batches or blocks have consecutive checked words."""
    windows = np.lib.stride_tricks.sliding_window_view(good, count, axis=1)
    return windows.all(axis=2).any(axis=1)


def _wants(candidate: Candidate) -> bool:
    return 4_000 <= candidate.width_hz <= 30_000 and candidate.on_air_s >= 0.2


def _spaced(hits: list[_Hit], gaps: tuple[float, ...], slack: float) -> int:
    """Sync words that have another one a frame before or after them."""
    at = np.array([hit.at for hit in hits])
    apart = np.abs(at[:, None] - at)
    near = np.zeros(apart.shape, bool)
    for gap in gaps:
        near |= np.abs(apart - gap) < slack
    return int(near.any(axis=1).sum())


def pocsag_idle_slots(words: list[int | None]) -> set[int]:
    """Find standard idle words and repeated address fillers within one batch."""
    idle = set()
    start = 0
    for word, group in groupby(words):
        stop = start + sum(1 for _ in group)
        if word is not None and not word >> 31:
            # Three copies span distinct frames, hence distinct recipients.
            # Preserve adjacent tone calls and an address followed by data.
            follows = stop < len(words) and (words[stop] or 0) >> 31
            if word == 0x7A89C197 or (stop - start >= 3 and not follows):
                idle.update(range(start, stop))
        start = stop
    return idle


class Pocsag:
    name = "pocsag"
    version = 6
    scope: Literal["channel"] = "channel"
    types = ("pocsag",)
    needs: tuple[str, ...] = ()
    facts = {  # noqa: RUF012 - the interface asks for a plain attribute
        "rate": Fact("bit/s", 512, 2400),
        "checked_words": Fact("", 1, 100_000),
        "batches": Fact("batches", 1, 10_000),
        "deviation": Fact("Hz", *DEVIATION_HZ),
    }

    SYNC = f"{0x7CD215D8:032b}"
    BATCH = 17 * 32
    WORDS_NEEDED = 8  # of 16; a random batch does it once in 10^10

    def __init__(self, *, normal_only: bool = False) -> None:
        # M.584: POCSAG sends a 1 on the lower frequency.
        self._polarity: Literal[-1, 1] | None = -1 if normal_only else None

    def wants(self, candidate: Candidate) -> bool:
        return _wants(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        frequency = _Frequency(subject)
        found = [
            self._at_rate(frequency, baud, subject.candidate.longest_s)
            for baud in (512, 1200, 2400)
        ]
        if not any(hit and hit.certainty == Certainty.DECODED for hit in found) and (
            weak := self._tone_batch(subject)
        ):
            yield weak
            return
        yield from (evidence for evidence in found if evidence)

    def _tone_syncs(
        self,
        hard: NDArray[np.int8],
        clock: NDArray[np.float64],
        period: float,
        sync: NDArray[np.int8],
    ) -> Iterator[tuple[int, NDArray[np.int64], NDArray[np.int8]]]:
        """Score every phase in order, but only sample the syncs of possible whole batches."""
        starts = clock.size - self.BATCH + 1
        places = clock[: starts + sync.size - 1]
        # Bound the index grid on long channels. Round after adding the phase:
        # half-sample ties round to even, which depends on the phase.
        block = max(1, 65536 // places.size)
        for first in range(0, round(period), block):
            phases = np.arange(first, min(first + block, round(period)))
            bits = hard[np.rint(places[:, None] + phases).astype(np.int64)]
            score = np.zeros((starts, phases.size), np.int8)
            for k, sign in enumerate(sync):
                if sign > 0:
                    score += bits[k : k + starts]
                else:
                    score -= bits[k : k + starts]
            strength = np.abs(score) if self._polarity is None else score * self._polarity
            # Only the last batch can run off the end on a later phase.
            strength[-1, np.rint(clock[-1] + phases) >= hard.size] = 0
            matches = strength >= 30
            for col in np.flatnonzero(matches.any(axis=0)):
                yield int(phases[col]), np.flatnonzero(matches[:, col])[:MAX_HITS], score[:, col]

    def _tone_batch(self, channel: Channel) -> Evidence | None:
        """Compare tone energies when phase differences are lost in noise at 512 bit/s."""
        if channel.rate_hz < 12000 or channel.iq.size < channel.rate_hz * self.BATCH / 512:
            return None
        rate = 48000
        iq = channel.resampled(rate)
        period = rate / 512
        if iq.size < self.BATCH * period:
            return None
        sync = np.array([int(c) for c in self.SYNC], np.int8) * 2 - 1
        times = np.arange(rate) / rate
        clock = np.arange(0, iq.size, period)
        batches: dict[int, int] = {}
        # Integrate a little under half a bit on each tone, then smooth the energy.
        # A single sampling phase has to explain sync and every word in a batch.
        for deviation in (3800, 3300, 4000):
            mixer = np.resize(np.exp(2j * np.pi * deviation * times).astype(np.complex64), iq.size)
            high, low = (
                np.abs(ndimage.uniform_filter1d(iq * m, 35)) ** 2 for m in (mixer.conj(), mixer)
            )
            hard = (ndimage.uniform_filter1d(high - low, 32) > 0).astype(np.int8) * 2 - 1
            for phase, starts, score in self._tone_syncs(hard, clock, period, sync):
                indices = np.rint(clock + phase).astype(np.int64)
                bits = hard[indices[indices < hard.size]]
                for start in starts:
                    at = int(indices[start])
                    raw = bits[start + 32 : start + self.BATCH]
                    words = (raw * np.sign(score[start]) > 0).astype(np.uint8).reshape(16, 32)
                    fixed, valid = _repair(words)
                    good = valid & (fixed == words).all(axis=1)
                    count = int(good.sum())
                    if count < (4 if abs(score[start]) == 32 else 5):
                        continue
                    if channel.candidate.longest_s < 576 / 512 and not _has_run(good[None], 4)[0]:
                        continue
                    if np.unique(words[good], axis=0).shape[0] < 2:
                        continue
                    # Reject a neighbour heard through the sidelobes of both filters.
                    part = slice(at, at + round(period * self.BATCH))
                    if min(high[part].mean(), low[part].mean()) < 0.02 * np.mean(
                        np.abs(iq[part]) ** 2
                    ):
                        continue
                    key = next((k for k in batches if abs(at - k) < period), at)
                    batches[key] = max(count, batches.get(key, 0))
        if not batches:
            return None
        total = sum(batches.values())
        return Evidence(
            "pocsag",
            Certainty.DECODED,
            score_count(total, 4),
            {"rate": 512, "checked_words": total, "batches": len(batches), "carries": "paging"},
        )

    def _at_rate(self, frequency: _Frequency, baud: int, longest_s: float) -> Evidence | None:
        hits = frequency.search(self.SYNC, baud, 0.8, polarity=self._polarity)
        if not hits:
            return None
        symbol = frequency.rate_hz / baud
        batches, words, passed = [], [], []
        for hit in hits:
            first = hit.at + 32 * symbol
            soft = frequency.after(hit, first, 512, baud)
            bits, good = _repair((soft > 0).astype(np.uint8).reshape(16, 32))
            good &= first + 32 * symbol * np.arange(1, 17) < frequency.sum.size
            if longest_s < 576 / baud and not _has_run(good[None], self.WORDS_NEEDED)[0]:
                continue
            if good.sum() >= self.WORDS_NEEDED:
                batches.append(hit)
                words.append(bits)
                passed.append(good)
        facts: dict[str, FactValue] = {"rate": baud}
        if not batches:
            count = _spaced(hits, (self.BATCH * symbol,), symbol)
            if count < 2 or longest_s < 576 / baud:
                return None
            facts |= {"batches": count, "carries": "paging"}
            return Evidence("pocsag", Certainty.MEASURED, score_count(count, 2), facts)
        text, busy = self._messages(batches, words, passed, symbol)
        facts |= {
            "batches": len(batches),
            "deviation": round(float(np.median([hit.deviation_hz for hit in batches]))),
            "carries": "paging" if busy else "idle",
        }
        good_words = int(np.sum(passed))
        facts["checked_words"] = good_words
        score = score_count(good_words, self.WORDS_NEEDED)
        return Evidence("pocsag", Certainty.DECODED, score, facts, content=text)

    def _messages(
        self, hits: list[_Hit], words: list[Bits], passed: list[NDArray[np.bool_]], symbol: float
    ) -> tuple[tuple[str, ...], bool]:
        """The text of each message, without the pager it was for."""
        out: list[str] = []
        parts: list[Bits] = []
        function: int | None = None
        busy = False
        last = -np.inf

        def finish() -> None:
            nonlocal function
            if parts:
                text = _numbers(parts) if function == 0 else _letters(parts)
                if text:
                    out.append(text)
            parts.clear()
            function = None

        for hit, rows, good in zip(hits, words, passed, strict=True):
            if abs(hit.at - last - self.BATCH * symbol) > symbol:
                finish()  # not the next batch of the same transmission
            last = hit.at
            packed = np.packbits(rows, axis=1).view(">u4").ravel()
            idle = pocsag_idle_slots(
                [int(w) if ok else None for w, ok in zip(packed, good, strict=True)]
            )
            for k, fine in enumerate(good.tolist()):
                row: Bits = rows[k]
                if fine and row[0] == 1:
                    if function is not None:
                        parts.append(row[1:21])
                    busy = True
                    continue
                finish()
                if fine and k not in idle:
                    function = int(row[19] * 2 + row[20])
                    busy = True
        finish()
        return tuple(out), busy


def _letters(parts: list[Bits]) -> str:
    bits = np.concatenate(parts)
    codes = bits[: bits.size // 7 * 7].reshape(-1, 7) @ (1 << np.arange(7))
    return "".join(chr(c) for c in codes.tolist() if 32 <= c < 127).strip()


def _numbers(parts: list[Bits]) -> str:
    codes = np.concatenate(parts).reshape(-1, 4) @ (1 << np.arange(4))
    return "".join("0123456789*U -)("[c] for c in codes.tolist()).strip()


class Flex:
    name = "flex"
    version = 5
    scope: Literal["channel"] = "channel"
    types = ("flex",)
    needs: tuple[str, ...] = ()
    facts = {  # noqa: RUF012 - the interface asks for a plain attribute
        "rate": Fact("bit/s", 1600, 6400),
        "levels": Fact("levels", 2, 4),
        "checked_words": Fact("", 1, 100_000),
        "frames": Fact("frames", 1, 10_000),
        "deviation": Fact("Hz", *DEVIATION_HZ),
    }

    MARKER = f"{0x59395555:032b}"
    # a 1 is the higher frequency; code: symbols a second, levels
    MODES = {  # noqa: RUF012
        0x78F3: (1600, 2),
        0x4F97: (1600, 4),
        0x84E7: (3200, 2),
        0x215F: (3200, 4),
        0xB383: (3200, 4),
    }
    BAUD = 1600
    FRAME_S = 1.875

    def __init__(self, *, normal_only: bool = False) -> None:
        self._polarity: Literal[-1, 1] | None = 1 if normal_only else None

    def wants(self, candidate: Candidate) -> bool:
        return _wants(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        frequency = _Frequency(subject)
        symbol = frequency.rate_hz / self.BAUD
        frames: list[tuple[_Hit, int]] = []
        checked = words = empty = 0
        short = subject.candidate.longest_s < 112 / self.BAUD
        for hit in frequency.search(self.MARKER, self.BAUD, 0.75, polarity=self._polarity):
            start = hit.at - 16 * symbol
            if not frequency.holds(start, 64, self.BAUD):
                continue
            mode = self._mode(frequency, hit, start)
            if mode is None:
                continue
            frames.append((hit, mode))
            if self._information(frequency, hit, start + 80 * symbol):
                checked += 1
                empty += self._empty(frequency, hit, start + 112 * symbol, mode)
                words += self._words(
                    frequency, hit, start + 112 * symbol, self.MODES[mode][0], short
                )
        if not frames:
            return
        # Noise matches the 64 bits of a sync word in under one recording in 10^5, and the frame information after it
        # then passes its code and checksum about once in 1,000 tries.
        spaced = _spaced([f[0] for f in frames], (self.FRAME_S * frequency.rate_hz,), 2 * symbol)
        if not checked and spaced < 2:
            return
        if not words and short:
            return
        modes = [mode for _, mode in frames]
        baud, levels = self.MODES[max(modes, key=modes.count)]
        facts: dict[str, FactValue] = {
            "rate": baud * (levels // 2),
            "levels": levels,
            "frames": len(frames),
            "deviation": round(float(np.median([f[0].deviation_hz for f in frames]))),
            "carries": "paging",
        }
        if checked:
            facts["checked_words"] = checked + words
        # An idle system still sends checked words, such as the date and the time.
        if checked and (not words or empty == len(frames)):
            facts["carries"] = "idle"
        sure = Certainty.DECODED if checked else Certainty.MEASURED
        yield Evidence("flex", sure, score_count(checked + words, 1), facts)

    def _mode(self, frequency: _Frequency, hit: _Hit, start: float) -> int | None:
        """The code before the marker is sent again, inverted, after it. It gives the speed."""
        soft = frequency.after(hit, start, 64, self.BAUD)
        bits = soft > 0
        marker = np.array([c == "1" for c in self.MARKER])
        for code in self.MODES:
            wanted = np.array([c == "1" for c in f"{code:016b}"])
            whole = np.concatenate([wanted, marker, ~wanted])
            if np.sum(bits != whole) <= 6:
                return code
        return None

    def _information(self, frequency: _Frequency, hit: _Hit, first: float) -> int | None:
        """The frame information word: code word, checksum and a cycle number that exists."""
        if not frequency.holds(first, 32, self.BAUD):
            return None
        soft = frequency.after(hit, first, 32, self.BAUD)
        value = _summed(*_repair((soft > 0).astype(np.uint8)[None]))
        return value if value is not None and (value >> 4) & 15 < 15 else None

    def _data(self, frequency: _Frequency, first: float, baud: int) -> float:
        """The middle of the first data symbol, given the middle of the slow symbol before it."""
        # The second sync takes 25 ms at the new speed.
        rate = frequency.rate_hz
        return first - 0.5 * rate / self.BAUD + 0.025 * rate + 0.5 * rate / baud

    def _empty(self, frequency: _Frequency, hit: _Hit, first: float, mode: int) -> bool:
        """Whether the block information word of every phase leaves no room for an address."""
        baud, levels = self.MODES[mode]
        streams = baud // self.BAUD
        data = self._data(frequency, first, baud)
        if not frequency.holds(data, 256 * streams, baud):
            return False
        soft = frequency.after(hit, data, 256 * streams, baud)
        for bits in (soft > 0, np.abs(soft) < 2 / 3)[: levels // 2]:
            for phase in range(streams):
                words = bits[phase::streams].astype(np.uint8).reshape(32, 8).T
                value = _summed(*_repair(words))
                # Addresses start after up to four information words and end where vectors start.
                if value is None or (value >> 8 & 3) + 1 != value >> 10 & 63:
                    return False
        return True

    def empty_frames(self, subject: Channel) -> Iterator[tuple[float, int, int, int]]:
        """Seconds to the sync word, mode, cycle and number of each frame without an address."""
        frequency = _Frequency(subject)
        symbol = frequency.rate_hz / self.BAUD
        for hit in frequency.search(self.MARKER, self.BAUD, 0.75, polarity=self._polarity):
            start = hit.at - 16 * symbol
            if not frequency.holds(start, 64, self.BAUD):
                continue
            mode = self._mode(frequency, hit, start)
            if mode is None:
                continue
            value = self._information(frequency, hit, start + 80 * symbol)
            if value is not None and self._empty(frequency, hit, start + 112 * symbol, mode):
                at = (hit.at - 0.5 * symbol) / frequency.rate_hz
                yield at, mode, value >> 4 & 15, value >> 8 & 127

    def _words(
        self, frequency: _Frequency, hit: _Hit, first: float, baud: int, require_run: bool
    ) -> int:
        """Good code words in the first phase. Its bit is the sign of the symbol at every speed."""
        short = frequency.rate_hz / baud
        data = self._data(frequency, first, baud)
        streams = baud // 1600
        soft = frequency.after(hit, data, 2816 * streams, baud)[::streams]
        times = data + np.arange(2816) * streams * short
        bits = (soft > 0).astype(np.uint8).reshape(11, 32, 8).transpose(0, 2, 1).reshape(-1, 32)
        inside = (times < frequency.sum.size - 1).reshape(11, 256).all(axis=1)
        _, good = _repair(bits)
        good = good.reshape(11, 8)
        if require_run:
            inside &= _has_run(good, 4)
        blocks = good.sum(axis=1) * inside
        return int(blocks[blocks >= 4].sum())


class Ermes:
    name = "ermes"
    version = 2
    scope: Literal["channel"] = "channel"
    types = ("ermes",)
    needs: tuple[str, ...] = ()
    facts = {  # noqa: RUF012 - the interface asks for a plain attribute
        "rate": Fact("bit/s", 6250, 6250),
        "batches": Fact("batches", 1, 10_000),
        "deviation": Fact("Hz", *DEVIATION_HZ),
    }

    BAUD = 3125
    # preamble 0010... and sync 100010100010000010100000101010, as pairs: 10 is the top level, 00 the lowest
    START = "010101010101010" + "101101001100111"
    BATCHES = (154 * 15, 190 * 15)  # symbols; the last batch of a 12-second group is longer

    def wants(self, candidate: Candidate) -> bool:
        return _wants(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        frequency = _Frequency(subject)
        hits = frequency.search(self.START, self.BAUD, 0.85)
        if len(hits) < 2:
            return
        symbol = frequency.rate_hz / self.BAUD
        count = _spaced(hits, tuple(size * symbol for size in self.BATCHES), 1.5 * symbol)
        if count < 2:
            return
        deviation = round(float(np.median([hit.deviation_hz for hit in hits])))
        facts: dict[str, FactValue] = {
            "rate": 6250,
            "batches": count,
            "deviation": deviation,
            "carries": "paging",
        }
        yield Evidence("ermes", Certainty.MEASURED, score_count(count, 2), facts)


DETECTORS = (Pocsag(), Flex(), Ermes())

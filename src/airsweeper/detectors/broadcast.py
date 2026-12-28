"""Broadcast FM: the 19 kHz stereo pilot, and RDS on its third harmonic.

Sources: ITU-R BS.450 (pilot at 8 to 10% of 75 kHz deviation) and IEC 62106 / EN 50067 (57 kHz
subcarrier, 1,187.5 bit/s differentially coded biphase symbols, 26-bit blocks whose check word is
mixed with an offset word).

RDS is decoded only after five blocks in sequence with the right offset words. For random bits that
has a chance of 2^-50 at each place it is tried, and it is tried at fewer than 10,000 places.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count, score_db

PILOT_HZ = 19_000.0
PILOT_DB = 12.0
PILOT_DEVIATION_HZ = (4_000.0, 11_000.0)  # 6 to 7.5 kHz by the standard
QUICK_S = 0.5
RDS_S = 4.0
MIN_RDS_RATE = 120_000
RDS_SPS = 16
CYCLES_A_BIT = 48  # the bit clock is the subcarrier divided by 48
BLOCK = 26
NEEDED_BLOCKS = 5
MIN_RDS_S = NEEDED_BLOCKS * BLOCK * CYCLES_A_BIT / (3 * PILOT_HZ)
CHECK_POLYNOMIAL = 0x5B9
OFFSETS = (0x0FC, 0x198, 0x168, 0x1B4)  # A, B, C, D
OFFSET_C2 = 0x350
MONO_BAND_HZ = (64_000_000, 108_000_000)


def _checks() -> NDArray[np.int64]:
    """What each of the 26 bits adds to the remainder of a block, first bit first."""
    out, value = [], 1
    for _ in range(BLOCK):
        out.append(value)
        value <<= 1
        if value & 0x400:
            value ^= CHECK_POLYNOMIAL
    return np.array(out[::-1], np.int64)


_CHECKS = _checks()


def _start(channel: Channel, seconds: float) -> NDArray[np.complex64]:
    """The longest stretch that is continuous in time, up to a limit."""
    piece = max(channel.pieces, key=lambda s: s.stop - s.start, default=slice(0, 0))
    return channel.iq[piece][: round(seconds * channel.rate_hz)]


def _frequency(iq: NDArray[np.complex64], rate_hz: float) -> NDArray[np.float32]:
    return (np.angle(iq[1:] * np.conj(iq[:-1])) * (rate_hz / (2 * np.pi))).astype(np.float32)


def _blocks(bits: NDArray[np.uint8]) -> tuple[int, int, list[tuple[int, int]]]:
    """The longest run of good blocks, how many are good, and the good ones as (place in group,
    data).
    """
    longest, _, found = _aligned_blocks(bits)
    return longest, len(found), found


def _aligned_blocks(bits: NDArray[np.uint8]) -> tuple[int, int, list[tuple[int, int]]]:
    """Return the longest run, complete word slots and good blocks on the winning phase."""
    count = bits.size - BLOCK + 1
    if bits.size < BLOCK * NEEDED_BLOCKS:
        return 0, 0, []
    remainder = np.zeros(count, np.int64)
    data = np.zeros(count, np.int64)
    for i in range(BLOCK):
        column = bits[i : i + count].astype(np.int64)
        remainder ^= column * _CHECKS[i]
        if i < 16:
            data = data << 1 | column
    best: tuple[int, int, list[tuple[int, int]]] = (0, 0, [])
    # Each valid word fixes the position of A modulo a group. Keep the
    # complete B, C or D blocks even if their A was before this cut.
    phases: dict[int, list[int]] = {}
    for index, offset in enumerate((*OFFSETS, OFFSET_C2)):
        place = 2 if offset == OFFSET_C2 else index
        for hit in np.flatnonzero(remainder == offset).tolist():
            phase = (hit - place * BLOCK) % (4 * BLOCK)
            phases.setdefault(phase, []).append(hit)
    slots = 0
    for phase, hits in phases.items():
        if len(hits) <= best[0]:
            continue
        hits.sort()
        longest = run = 1
        for i in range(1, len(hits)):
            run = run + 1 if hits[i] - hits[i - 1] == BLOCK else 1
            longest = max(longest, run)
        if (longest, len(hits)) <= best[:2]:
            continue
        found = [((pos - phase) // BLOCK, int(data[pos])) for pos in hits]
        best = (longest, len(hits), found)
        # A phase locates group A modulo 104 bits. B, C or D may be the
        # first whole word in the cut. Neither clipped end is a trial.
        slots = (bits.size - phase % BLOCK) // BLOCK
    return best[0], slots, best[2]


def _station(found: list[tuple[int, int]]) -> str | None:
    """The station name from groups of type 0, when all four parts were received."""
    blocks = dict(found)
    parts: dict[int, str] = {}
    for index, value in found:
        if index % 4 == 1 and value >> 12 == 0 and index + 2 in blocks:
            pair = blocks[index + 2]
            letters = chr(pair >> 8) + chr(pair & 0xFF)
            parts[value & 3] = "".join(c if " " <= c <= "~" else "?" for c in letters)
    return "".join(parts[i] for i in range(4)).strip() if len(parts) == 4 else None


class Service(TypedDict, total=False):
    """Fields from checked RDS groups. No raw blocks or programme samples."""

    pi: str
    pty: int
    af_khz: list[int]
    radiotext: str


def metadata(found: list[tuple[int, int]], *, include_text: bool = False) -> Service:
    """IEC 62106 groups 0A and 2A/B. Do not assemble RadioText for metadata-only readers."""
    blocks = dict(found)
    result: Service = {}
    af: set[int] = set()
    text: dict[int, bytes] = {}
    cycle = None
    skip_pair = False
    for index, pi in found:
        if index % 4 or index + 1 not in blocks:
            continue
        b = blocks[index + 1]
        if result.get("pi") != f"{pi:04X}":
            result = {"pi": f"{pi:04X}"}
            text.clear()
            af.clear()
            skip_pair = False
        result["pty"] = (b >> 5) & 31
        c, d = blocks.get(index + 2), blocks.get(index + 3)
        if b >> 11 == 0 and c is not None:
            for code in c.to_bytes(2):
                if skip_pair:
                    skip_pair = False
                elif code == 250:  # following frequency is LF/MF, not VHF
                    skip_pair = True
                elif 1 <= code <= 204:
                    af.add(87500 + 100 * code)
        if not include_text or b >> 12 != 2:
            continue
        short = bool(b & 0x800)
        current = (short, b & 16)
        if current != cycle:
            text.clear()
            cycle = current
        if d is None or (not short and c is None):
            continue
        segment = b & 15
        part = d.to_bytes(2)
        if not short and c is not None:
            part = c.to_bytes(2) + part
        if segment in text and text[segment] != part:
            text.clear()
        text[segment] = part
    if af:
        result["af_khz"] = sorted(af)
    joined = b""
    for i in range(16):
        if i not in text:
            break
        joined += text[i]
    if joined:
        letters = joined.partition(b"\r")[0]
        result["radiotext"] = "".join(chr(c) if 32 <= c <= 126 else "?" for c in letters).rstrip()
    return result


def _rds_bits(
    multiplex: NDArray[np.float32], rate_hz: float, subcarrier_hz: float
) -> NDArray[np.uint8]:
    size = fft.next_fast_len(multiplex.size - 64, real=True)
    size = min(size, multiplex.size)
    spectrum = fft.rfft(multiplex[:size])
    points = round(size * RDS_SPS * subcarrier_hz / CYCLES_A_BIT / rate_hz)
    middle = round(subcarrier_hz * size / rate_hz)
    half = min(points // 2 - 1, round(2_400.0 * size / rate_hz))
    part = np.zeros(points, np.complex64)
    part[: half + 1] = spectrum[middle : middle + half + 1]
    part[-half:] = spectrum[middle - half : middle]
    base = fft.ifft(part)
    rate = points * rate_hz / size
    base *= np.exp(
        -2j * np.pi * (subcarrier_hz - middle * rate_hz / size) / rate * np.arange(points)
    )
    # squaring removes the data and leaves a line at twice what is left of the offset
    squared = np.abs(fft.fft(base**2, 4 * points))
    step = rate / (4 * points)
    reach = round(30.0 / step)
    near = np.concatenate([squared[: reach + 1], squared[-reach:]])
    top = int(np.argmax(near))
    offset = (top if top <= reach else top - near.size) * step / 2
    base *= np.exp(-2j * np.pi * offset / rate * np.arange(points))
    kernel = np.concatenate([np.ones(RDS_SPS // 2), -np.ones(RDS_SPS // 2)])
    symbols = signal.oaconvolve(base, kernel, mode="same")
    period = rate * CYCLES_A_BIT / (subcarrier_hz + offset)
    count = int(points / period) - 1
    at = np.arange(count) * period
    grid = [symbols[np.rint(at + t).astype(int)] for t in range(RDS_SPS)]
    best = max(grid, key=lambda values: float(np.sum(np.abs(values) ** 2)))
    turn = np.exp(-0.5j * np.angle(np.sum(best**2)))
    hard = (np.real(best * turn) > 0).astype(np.uint8)
    return hard[1:] ^ hard[:-1]


def checked_blocks(
    iq: NDArray[np.complex64], rate: int, *, stereo: bool = False
) -> list[tuple[int, int]]:
    """Return checked service blocks only after a run of five consecutive offset words."""
    return blocks_with_checks(iq, rate, stereo=stereo)[0]


def blocks_with_checks(
    iq: NDArray[np.complex64], rate: int, *, stereo: bool = False
) -> tuple[list[tuple[int, int]], tuple[int, int]]:
    """Count one offset check per whole block only when the five-word lock holds."""
    if rate < MIN_RDS_RATE or iq.size < MIN_RDS_S * rate:
        return [], (0, 0)
    multiplex = _frequency(iq, rate)
    if iq.size < 0.2 * rate and abs(np.mean(multiplex)) > 10000:
        return [], (0, 0)
    subcarrier = 3 * PILOT_HZ
    if stereo:  # the subcarrier is locked to the pilot, which is far easier to measure
        size = multiplex.size
        t = np.arange(size) / rate
        tone = multiplex * np.exp(-2j * np.pi * PILOT_HZ * t)
        parts = tone[: size // 20 * 20].reshape(20, -1).mean(axis=1)
        turn = np.angle(np.sum(parts[1:] * np.conj(parts[:-1])))
        subcarrier += 3 * float(turn) / (2 * np.pi) * rate / (size // 20)
    longest, slots, found = _aligned_blocks(_rds_bits(multiplex, rate, subcarrier))
    if longest < NEEDED_BLOCKS:
        return [], (0, 0)
    return found, (len(found), slots - len(found))


@dataclass
class RdsChecks:
    """One examination's block totals, unavailable below the RDS sample rate."""

    counts: tuple[int, int] | None = None


class BroadcastFm:
    name = "broadcast-fm"
    version = 4
    scope: Literal["channel"] = "channel"
    types = ("wfm", "rds")
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "stereo": Fact(flag=True),
        "deviation": Fact("kHz", 0.0, 200.0),
        "rds_blocks": Fact("blocks", 0, 100_000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 55_000 <= candidate.width_hz <= 400_000 and candidate.longest_s >= MIN_RDS_S

    def examine(
        self,
        subject: Channel,
        context: Context,
        *,
        service: Service | None = None,
        checks: RdsChecks | None = None,
    ) -> Iterable[Evidence]:
        """Supply an empty service for metadata-only reads, without assembling any text."""
        rate = subject.rate_hz
        if checks is not None:
            checks.counts = (0, 0) if rate >= MIN_RDS_RATE else None
        iq = _start(subject, QUICK_S)
        if rate < MIN_RDS_RATE or iq.size < MIN_RDS_S * rate:
            return
        multiplex = _frequency(iq, rate)
        # A short, off-centre cut can still contain a valid adjacent programme.
        # Allow 10 kHz carrier error, an empirical attribution tolerance.
        if iq.size < 0.2 * rate and abs(np.mean(multiplex)) > 10000:
            return
        multiplex -= np.median(multiplex)
        size = round(rate / 25)
        freqs, power = signal.welch(multiplex, rate, nperseg=size, scaling="spectrum")
        around = power[(freqs > PILOT_HZ - 1_500) & (freqs < PILOT_HZ + 1_500)]
        near = np.abs(freqs - PILOT_HZ) < 60
        height = float(power[near].max())
        margin = 10 * float(np.log10(height / np.median(around)))
        pilot = float(np.sqrt(2 * height))
        deviation = float(np.percentile(np.abs(multiplex), 99)) / 1000
        stereo = margin >= PILOT_DB and PILOT_DEVIATION_HZ[0] <= pilot <= PILOT_DEVIATION_HZ[1]
        if iq.size < 0.2 * rate:
            # A short pilot alone can leak in from a neighbouring programme.
            if stereo:
                yield from self._rds(subject, stereo, service, checks)
            return
        if stereo and deviation > 100:
            # Wide digital signals can mimic the pilot. Above the mono deviation
            # ceiling, require independent evidence from checked RDS blocks.
            yield from self._rds(subject, stereo, service, checks)
            return
        if stereo:
            yield Evidence(
                "wfm",
                Certainty.MEASURED,
                score_db(margin - PILOT_DB),
                {"stereo": True, "deviation": round(deviation, 1)},
            )
        elif not self._programme(subject, iq, freqs, power, deviation):
            return
        else:
            yield Evidence(
                "wfm",
                Certainty.LIKELY,
                0.0,
                {"stereo": False, "deviation": round(deviation, 1)},
            )
        yield from self._rds(subject, stereo, service, checks)

    def _programme(
        self,
        channel: Channel,
        iq: NDArray[np.complex64],
        freqs: NDArray[np.float64],
        power: NDArray[np.float32],
        deviation_khz: float,
    ) -> bool:
        """Wide FM without a pilot, that carries audio: steady level, and tones that end at 15 kHz."""
        if not MONO_BAND_HZ[0] <= channel.centre_hz <= MONO_BAND_HZ[1]:
            return False
        level = np.abs(iq)
        wobble = float(level.var() - channel.noise_power / 2) / float(level.mean()) ** 2
        low = float(power[(freqs > 50) & (freqs < 5_000)].sum())
        high = float(power[(freqs > 5_000) & (freqs < 15_000)].sum())
        above = float(power[(freqs > 17_000) & (freqs < 27_000)].sum())
        return wobble < 0.06 and 15 <= deviation_khz <= 100 and low > high > 0 and low > 30 * above

    def _rds(
        self, channel: Channel, stereo: bool, service: Service | None, checks: RdsChecks | None
    ) -> Iterable[Evidence]:
        found, counts = blocks_with_checks(_start(channel, RDS_S), channel.rate_hz, stereo=stereo)
        if checks is not None:
            checks.counts = counts
        if not found:
            return
        good = len(found)
        content = []
        info = metadata(found, include_text=service is None)
        if service is not None:
            service.update(info)
        else:
            # Only the sweep's gated content field carries text. Keep slot zero for the name.
            name = _station(found)
            if name or info:
                content.append(name or "")
        if info and service is None:
            content.extend((f"PI {info['pi']}", f"PTY {info['pty']}"))
            if "af_khz" in info:
                content.append("AF kHz " + ", ".join(map(str, info["af_khz"])))
            if info.get("radiotext"):
                content.append("RadioText " + info["radiotext"])
        yield Evidence(
            "rds",
            Certainty.DECODED,
            score_count(good, NEEDED_BLOCKS),
            {"stereo": stereo, "rds_blocks": good},
            content=tuple(content),
        )


DETECTORS = (BroadcastFm(),)
